"""S4: поведінка чистого розрахунку плану самовивозу."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from price_radar.app.planning import (
    PlanCandidate,
    PlanCriteria,
    PlanInputs,
    PlanItem,
    PlanPosition,
    PlanStore,
    plan,
)
from price_radar.app.providers.base import Offer, Store
from price_radar.app.quantity_offers import PublicQuantityOffer, QuantityTerm
from price_radar.app.server import _parse_plan

_NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)


@pytest.mark.parametrize(("explicit", "expected"), [
    ({}, PlanCriteria(mode="deals_first", max_stores=1, max_distance_km=2, store_penalty_uah=Decimal(70),
                      deals_premium_pct=Decimal(5), max_overbuy_ratio=Decimal(1))),
    ({"mode": "cheapest", "max_stores": 3, "max_distance_km": None,
      "store_penalty_uah": 0, "deals_premium_pct": 0, "max_overbuy_ratio": 2},
     PlanCriteria(mode="cheapest", max_stores=3, store_penalty_uah=Decimal(0),
                  deals_premium_pct=Decimal(0), max_overbuy_ratio=Decimal(2))),
    ({"max_distance_km": 0, "deals_premium_pct": 0},
     PlanCriteria(mode="deals_first", max_stores=1, max_distance_km=0, store_penalty_uah=Decimal(70),
                  deals_premium_pct=Decimal(0), max_overbuy_ratio=Decimal(1))),
])
def test_plan_request_criteria_override_policy_even_with_zero_and_no_distance_limit(explicit, expected):
    defaults = {"mode": "deals_first", "max_stores": 1, "max_distance_km": 2,
                "store_penalty_uah": 70, "deals_premium_pct": 5, "max_overbuy_ratio": 1}
    _, criteria = _parse_plan({"items": [{"query": "гречка", "amount": 1}], "criteria": explicit},
                              ("atb", "silpo", "metro"), defaults)
    assert criteria == expected


def _store(chain, *, store_id=None, distance=1.0, online=False, fee="0", free_from=None):
    return PlanStore(
        Store(chain, store_id or chain, chain.upper(), "вул. Тестова, 1", 0, 0, city="Київ",
              pickup_mode="online_pickup" if online else "shelf"),
        distance, f"https://{chain}.example", Decimal(fee), Decimal(free_from) if free_from else None,
    )


def _offer(store, price, *, product_id="1", size=None, size_unit=None, qty=None,
           stock="in_stock", verdict="normal", ref=None, category=None, age=0, **kwargs):
    return PlanCandidate(
        Offer(store.store.chain, store.store.store_id, "store", product_id, f"Товар {product_id}",
              Decimal(price), f"{store.site}/{product_id}", stock, _NOW - timedelta(hours=age),
              size_value=Decimal(size) if size else None, size_unit=size_unit,
              stock_qty=Decimal(qty) if qty is not None else None, category=category, **kwargs),
        verdict, Decimal(ref) if ref is not None else None,
    )


def _position(*candidates, amount="1", unit="pack", query="гречка", product_key=None, tracked=True):
    return PlanPosition(PlanItem(Decimal(amount), unit, None if product_key else query, product_key), candidates, tracked)


def _plan(stores, *positions, **kwargs):
    result = plan(PlanInputs(_NOW, positions, tuple(stores)), PlanCriteria(**kwargs))
    return json.loads(json.dumps(result, ensure_ascii=False, allow_nan=False))


def _only(result):
    store, = result["stores"]
    row, = store["items"]
    return store, row


@pytest.mark.parametrize(("amount", "reached"), [("2", False), ("3", True), ("4", True)])
def test_quantity_threshold_explains_selection_without_changing_prices(amount, reached):
    silpo = _store("silpo")
    fact = PublicQuantityOffer("від 3 шт — 10.00 ₴", (
        QuantityTerm("threshold", "piece", _NOW + timedelta(hours=1), threshold=Decimal(3)),
    ))
    offer = _offer(silpo, "20", qty="10")
    baseline = _plan((silpo,), _position(offer, amount=amount))
    with_fact = replace(offer, offer=replace(offer.offer, public_quantity=fact))
    actual = _plan((silpo,), _position(with_fact, amount=amount))
    explanation, = actual["stores"][0].pop("quantity_explanations")
    assert explanation["reached"] is reached
    assert explanation["selected"] == float(amount)
    assert explanation["threshold"] == 3
    assert "bundles" not in explanation
    assert actual == baseline


def test_threshold_explanations_never_add_units_from_another_store():
    local = _store("silpo", store_id="local")
    other = _store("silpo", store_id="other")
    fact = PublicQuantityOffer("від 3 шт", (
        QuantityTerm("threshold", "piece", _NOW + timedelta(hours=1), threshold=Decimal(3)),
    ))
    result = _plan(
        (local, other),
        _position(_offer(local, "20", qty=2, public_quantity=fact), amount="2"),
        _position(_offer(other, "20", qty=2, public_quantity=fact), amount="2"),
        max_stores=2, store_penalty_uah=Decimal(0),
    )
    left, right = result["stores"]
    for store in (left, right):
        condition, = store["quantity_explanations"]
        assert (condition["selected"], condition["reached"]) == (2, False)


def test_threshold_keeps_different_conditions_separate_for_same_sku_and_store():
    silpo = _store("silpo")
    expiry = _NOW + timedelta(hours=1)
    first, second = (
        _offer(silpo, "20", qty=10, public_quantity=PublicQuantityOffer(f"від {n} шт", (
            QuantityTerm("threshold", "piece", expiry, threshold=Decimal(n)),
        ))) for n in (3, 4)
    )
    result = _plan((silpo,), _position(first, amount="2"), _position(second, amount="2"))
    explanations = result["stores"][0]["quantity_explanations"]
    assert [(row["threshold"], row["selected"], row["reached"]) for row in explanations] == [
        (3, 2, False), (4, 2, False),
    ]


@pytest.mark.parametrize(("rows", "maximum", "bundles", "remaining", "uncertain"), [
    (("3",), 1, 1, 0, False),
    (("5",), None, 1, 2, False),
    (("7",), 1, 1, 4, False),
    (("7",), 2, 2, 1, False),
    (("7",), None, 1, 4, True),
    (("1", "2"), 1, 1, 0, False),
])
def test_two_plus_one_combines_only_chosen_units(rows, maximum, bundles, remaining, uncertain):
    silpo = _store("silpo")
    expiry = _NOW + timedelta(hours=1)
    fact = PublicQuantityOffer("купуєте 2, третя така сама одиниця безплатно", (
        QuantityTerm("two_plus_one", "piece", expiry, max_bundles=maximum),
    ))
    offer = _offer(silpo, "20", qty="10", public_quantity=fact)
    result = _plan((silpo,), *(_position(offer, amount=amount) for amount in rows))
    explanation, = result["stores"][0]["quantity_explanations"]
    assert explanation["bundles"] == bundles
    assert explanation["remaining"] == remaining
    assert explanation["repeat_unknown"] is uncertain
    assert result["total"] == sum(int(amount) * 20 for amount in rows)


@pytest.mark.parametrize(("stock", "weighted", "age", "expires"), [
    ("unknown", False, 0, 1), ("in_stock", True, 0, 1),
    ("in_stock", False, 25, 1), ("in_stock", False, 0, 0),
])
def test_unconfirmed_or_expired_term_never_claims_threshold(stock, weighted, age, expires):
    silpo = _store("silpo")
    fact = PublicQuantityOffer("від 3 шт", (
        QuantityTerm("threshold", "piece", _NOW + timedelta(hours=expires), threshold=Decimal(3)),
    ))
    offer = _offer(silpo, "20", stock=stock, weighted=weighted, age=age, public_quantity=fact)
    result = _plan((silpo,), _position(offer, amount="3", unit="kg" if weighted else "pack"))
    explanation, = result["stores"][0]["quantity_explanations"]
    assert explanation["kind"] == "reference"
    assert "reached" not in explanation


@pytest.mark.parametrize(("amount", "chain", "packs", "total"), [("2", "silpo", 2, 109.80), ("4", "atb", 5, 199.50)])
def test_cost_of_covering_request_not_price_per_kg(amount, chain, packs, total):
    silpo, atb = _store("silpo"), _store("atb")
    position = _position(_offer(silpo, "54.90", size="1000", size_unit="g"),
                         _offer(atb, "39.90", size="800", size_unit="g"), amount=amount, unit="kg")
    result = _plan((silpo, atb), position)
    store, row = _only(result)
    assert store["store"]["chain"] == chain
    assert row["packs"] == row["quantity"] == packs
    assert row["requested"] == {"amount": float(amount), "unit": "kg"}
    assert row["sum"] == result["total"] == total


@pytest.mark.parametrize(("qty", "take", "total", "is_partial"), [("2", 1.375, 110, False), ("0.625", 0.625, 50, True)])
def test_weighted_offer_uses_exact_kg(qty, take, total, is_partial):
    silpo = _store("silpo")
    offer = _offer(silpo, "80", qty=qty, weighted=True, size="100", size_unit="g")
    result = _plan((silpo,), _position(offer, amount="1.375", unit="kg"))
    _, row = _only(result)
    assert row["packs"] == 1.375
    assert row["quantity"] == take
    assert row["available_qty"] == float(qty)
    assert row["sum"] == total
    assert result["partial"] == ([row] if is_partial else [])


@pytest.mark.parametrize("different_stores", [False, True])
def test_cheapest_breaks_equal_purchase_cost_by_unit_price(different_stores):
    silpo = _store("silpo", distance=2)
    other = _store("atb") if different_stores else silpo
    offer_a = _offer(other, "40", product_id="a", size="500", size_unit="g")
    offer_b = _offer(silpo, "80", product_id="b", size="1250", size_unit="g")
    _, row = _only(_plan((other, silpo), _position(offer_a, offer_b, amount="1", unit="kg")))
    assert row["product_key"] == "silpo:b"


@pytest.mark.parametrize("stock", ["in_stock", "running_out", "unknown"])
def test_skip_unavailable_offer_and_accept_unknown_quantity(stock):
    silpo, atb = _store("silpo"), _store("atb", distance=2)
    absent = _offer(silpo, "1", stock="out_of_stock")
    zero = _offer(silpo, "1", product_id="zero", qty="0")
    result = _plan((silpo, atb), _position(absent, zero, _offer(atb, "20", stock=stock)),
                   _position(absent, zero, product_key="silpo:1"))
    _, row = _only(result)
    assert row["product_key"] == "atb:1"
    assert row["stock"] == stock
    assert row["available_qty"] is None
    missing, = result["unavailable"]
    assert missing["product_key"] == "silpo:1"
    assert missing["requested"] == {"amount": 1, "unit": "pack"}
    assert missing["reason"]


def test_partial_does_not_mix_offers_and_prefers_full_cover_when_available():
    silpo, atb = _store("silpo"), _store("atb")
    partial_a = _offer(silpo, "20", qty="2", ref="27")
    partial_b = _offer(silpo, "35", product_id="2", qty="2")
    result = _plan((silpo, atb), _position(partial_a, partial_b, amount="4"))
    _, row = _only(result)
    assert row["product_key"] == "silpo:1"
    assert row["packs"] == 4 and row["available_qty"] == row["quantity"] == 2
    assert row["sum"] == result["total"] == 40
    assert row["savings"] == 14
    assert any("залишок" in note for note in row["notes"])
    assert result["partial"] == [row] and result["unavailable"] == []
    _, covered = _only(_plan((silpo, atb), _position(partial_a, partial_b, _offer(atb, "90"), amount="4")))
    assert covered["product_key"] == "atb:1" and covered["quantity"] == 4


@pytest.mark.parametrize(("with_bottle", "ratio", "expected"), [(True, "1.5", "atb:1"), (False, "1.5", "silpo:1"), (True, "3", "silpo:1")])
def test_overbuy_ratio(with_bottle, ratio, expected):
    silpo, atb = _store("silpo"), _store("atb")
    multi = _offer(silpo, "30", size="9000", size_unit="ml")
    bottle = _offer(atb, "18", size="1500", size_unit="ml")
    candidates = (multi, bottle) if with_bottle else (multi,)
    _, row = _only(_plan((silpo, atb), _position(*candidates, amount="3", unit="l"),
                         max_overbuy_ratio=Decimal(ratio)))
    assert row["product_key"] == expected
    if not with_bottle:
        assert any("купуєте 9 л замість 3 л" in note for note in row["notes"])


@pytest.mark.parametrize(("mode", "great_price", "premium", "expected"), [
    ("deals_first", "105", "15", "novus"), ("deals_first", "115", "15", "novus"),
    ("deals_first", "125", "15", "atb"), ("deals_first", "105", "4", "atb"),
    ("cheapest", "105", "15", "atb"),
])
def test_deals_first_premium(mode, great_price, premium, expected):
    atb, novus = _store("atb"), _store("novus")
    position = _position(_offer(atb, "100"), _offer(novus, great_price, verdict="great"), query="кава")
    store, _ = _only(_plan((atb, novus), position, mode=mode, deals_premium_pct=Decimal(premium)))
    assert store["store"]["chain"] == expected


def test_good_beats_fake_when_great_exceeds_premium():
    atb, novus, silpo = _store("atb"), _store("novus"), _store("silpo")
    result = _plan((atb, novus, silpo), _position(_offer(atb, "105", verdict="good"),
                   _offer(novus, "120", verdict="great"), _offer(silpo, "100", verdict="fake")), mode="deals_first")
    _, row = _only(result)
    assert row["product_key"] == "atb:1"
    assert any("фейков" in note and "Сільпо" in note for note in row["notes"])


@pytest.mark.parametrize(("fake_price", "expected"), [("120", "varus:1"), ("95", "silpo:1")])
def test_fake_discount_uses_actual_price(fake_price, expected):
    silpo, varus = _store("silpo"), _store("varus")
    result = _plan((silpo, varus), _position(_offer(silpo, fake_price, verdict="fake", old_price=Decimal(200)),
                                           _offer(varus, "100")), mode="deals_first")
    _, row = _only(result)
    assert row["product_key"] == expected
    assert any("фейков" in note and "Сільпо" in note for note in row["notes"])


@pytest.mark.parametrize("category", ["молочні", "м'ясо", "риба", "овочі", "фрукти", "хліб"])
def test_no_stock_up_for_perishables(category):
    silpo = _store("silpo")
    _, row = _only(_plan((silpo,), _position(_offer(silpo, "20", verdict="great", category=category))))
    assert "stock_up_qty" not in row
    assert all("про запас" not in note for note in row["notes"])


def test_stock_up_and_savings_for_tracked_nonperishable_offer():
    atb = _store("atb")
    _, row = _only(_plan((atb,), _position(_offer(atb, "40", verdict="great", ref="60", category="кава"), amount="3")))
    assert row["stock_up_qty"] == 6
    assert row["sum"] == 120 and row["savings"] == 60
    assert any("про запас" in note for note in row["notes"])


def test_one_off_position_with_no_savings():
    atb = _store("atb")
    _, row = _only(_plan((atb,), _position(_offer(atb, "30", ref="45"), query="свічки для торта", tracked=False)))
    assert row["savings"] is None
    assert "додати у стеження" in row["notes"]


@pytest.mark.parametrize(("second_price", "expected", "total"), [("412", ["silpo"], 830), ("300", ["atb", "silpo"], 700)])
def test_store_penalty_prioritizes_one_stop_only_if_savings_are_small(second_price, expected, total):
    silpo, atb = _store("silpo"), _store("atb")
    a = _position(_offer(silpo, "400"))
    b = _position(_offer(silpo, "430", product_id="2"), _offer(atb, second_price, product_id="2"), query="рис")
    result = _plan((silpo, atb), a, b)
    assert [s["store"]["chain"] for s in result["stores"]] == expected
    assert result["total"] == total


def test_full_coverage_precedes_price_and_respects_store_limit():
    atb, silpo, varus = _store("atb"), _store("silpo"), _store("varus")
    a = _position(_offer(atb, "10"))
    b = _position(_offer(atb, "20", product_id="2"), query="молоко")
    c = _position(_offer(silpo, "40"), query="хліб")
    d = _position(_offer(varus, "45"), query="чай")
    result = _plan((varus, silpo, atb), a, b, c, d)
    assert [s["store"]["chain"] for s in result["stores"]] == ["atb", "silpo"]
    assert [item["query"] for item in result["unavailable"]] == ["чай"]
    capped = _plan((varus, silpo, atb), a, b, c, d, max_stores=1)
    assert [s["store"]["chain"] for s in capped["stores"]] == ["atb"]
    assert [item["query"] for item in capped["unavailable"]] == ["хліб", "чай"]


def test_distance_chain_and_sale_unit_filters():
    atb, silpo, varus = _store("atb", distance=2), _store("silpo", distance=5), _store("varus", distance=1)
    a = _position(_offer(atb, "50"), _offer(silpo, "5"), _offer(varus, "1"))
    b = _position(_offer(atb, "3", product_id="2", size="1000", size_unit="ml"), amount="1", unit="kg", query="борошно")
    result = _plan((varus, silpo, atb), a, b, chains=frozenset({"atb", "silpo"}), max_distance_km=2)
    _, row = _only(result)
    assert row["product_key"] == "atb:1"
    assert result["unavailable"][0]["query"] == "борошно"


def test_distance_then_store_id_and_stable_item_order():
    a, b, c = (_store("atb", store_id="a", distance=2), _store("atb", store_id="b"),
               _store("atb", store_id="c"))
    first = _position(*(_offer(store, "40", product_id="2") for store in (a, c, b)))
    second = _position(*(_offer(store, "30") for store in (c, a, b)))
    result = _plan((c, a, b), first, second)
    assert result == _plan((b, a, c), first, second)
    store, = result["stores"]
    assert store["store"]["store_id"] == "b"
    assert [row["product_key"] for row in store["items"]] == ["atb:2", "atb:1"]


@pytest.mark.parametrize(("price", "fee", "total"), [("247", 69, 316), ("499", 0, 499), ("520", 0, 520)])
def test_eva_pickup_fee_and_free_threshold(price, fee, total):
    eva = _store("eva", online=True, fee="69", free_from="499")
    result = _plan((eva,), _position(_offer(eva, price), query="шампунь"))
    store, row = _only(result)
    assert store["fee"] == fee
    assert store["sum"] == result["total"] == total
    assert row["sum"] == float(price)
    assert store["store"]["pickup_mode"] == "online_pickup"
    assert store["store"]["chain_name"] == "EVA"
    assert "онлайн-видача, не сьогодні" in store["store"]["pickup_hint"]
    assert "безкоштовно від 499 ₴" in store["store"]["pickup_hint"]
    assert "«Точки видачі EVA.UA»" in store["store"]["pickup_hint"]
    assert store["store"]["site"] == eva.site
    assert row["url"] == f"{eva.site}/1"


def test_eva_threshold_uses_actual_subtotal_of_all_selected_items():
    eva, avrora = _store("eva", online=True, fee="69", free_from="499"), _store("avrora")
    a = _position(_offer(eva, "247"), _offer(avrora, "255"), query="шампунь")
    b = _position(_offer(eva, "252", product_id="2"), _offer(avrora, "255", product_id="2"), query="мило")
    result = _plan((eva, avrora), a, b)
    store, = result["stores"]
    assert store["store"]["chain"] == "eva"
    assert store["fee"] == 0
    assert store["sum"] == result["total"] == 499


def test_unused_stores_do_not_affect_fee_or_pickup_hint():
    eva, avrora = _store("eva", online=True, fee="69", free_from="499"), _store("avrora", fee="999")
    result = _plan((eva, avrora), _position(_offer(eva, "247"), _offer(avrora, "300")))
    store, _ = _only(result)
    assert result["total"] == store["sum"] == 300
    assert store["fee"] == 0
    assert store["store"]["chain"] == "avrora"
    assert store["store"]["chain_name"] == "Аврора"
    assert "з полиці" in store["store"]["pickup_hint"]
    assert "«Самовивіз з магазину»" in store["store"]["pickup_hint"]


def test_only_used_stale_offers_are_returned_once():
    atb, avrora = _store("atb"), _store("avrora")
    old = _offer(avrora, "20", age=30)
    borderline = _offer(avrora, "25", age=24, product_id="2")
    expensive = _offer(atb, "100", age=50)
    result = _plan((atb, avrora), _position(old, expensive), _position(old), _position(borderline))
    assert result["stale"] == [{"chain": "avrora", "store_id": "avrora", "product_key": "avrora:1",
                                 "last_seen": old.offer.seen_at.isoformat()}]
