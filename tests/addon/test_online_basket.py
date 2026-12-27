from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import json

import pytest

from price_radar.app.history.contract import QuantityTier
from price_radar.app.online.basket import (
    BasketNeed, BasketOffer, BasketOrder, BasketPrice, CheckoutContext, DeliveryRate, FeeRule, ManualDelivery, OrderKey,
    QuoteLine, SearchLimits, Shipment, basket_payload, compare_basket, tier_subtotal_cents,
)

NOW = datetime(2026, 12, 26, 10, tzinfo=UTC)
CHECKOUT = CheckoutContext("пункт-1", "пункт видачі", "картка")
SHOP = OrderKey("shop", "A", "store-1")
WEB = OrderKey("web", "A", "order-1")
OTHER = OrderKey("web", "B", "order-1")


def rate(cents, **terms):
    return replace(DeliveryRate(checkout=CHECKOUT, source="seller", checked_at=NOW, valid_until=NOW + timedelta(hours=2),
                                cents=cents), **terms)


def shipment(id="ship", rates=(), **terms):
    return replace(Shipment(id=id, rates=rates, fee_cents=0), **terms)


def local(key=SHOP, **terms):
    return replace(BasketOrder(key=key, channel="local", fee_cents=0), **terms)


def web(delivery=0, *, key=WEB, shipments=None, **terms):
    if shipments is None:
        shipments = (shipment(rates=(rate(delivery),) if delivery is not None else ()),)
    return replace(BasketOrder(key=key, channel="online", fee_cents=0, shipments=shipments), **terms)


def offer(item, cost, *, key=SHOP, id=None, stock="100", **terms):
    return replace(BasketOffer(
        item_id=item, order=key, offer_id=id or item, checked_at=NOW, stock=D(stock) if stock is not None else None,
        price=cost if isinstance(cost, (BasketPrice, tuple)) else BasketPrice(price=D(cost)),
        shipment_id="ship" if key.source == "web" else None, fee_cents=0,
    ), **terms)


def run(needs, offers, orders, **terms):
    return compare_basket(tuple(BasketNeed(item, D(quantity), *unit) for item, quantity, *unit in needs),
                          offers, orders, **({"now": NOW, "checkout": CHECKOUT} | terms))


def modes(result):
    return {mode.mode: mode for mode in result.modes}


def tier(minimum, maximum, cost, *, mode="all", pack="1", step="1", unit="piece"):
    return QuantityTier(minimum=D(minimum), maximum=D(maximum) if maximum is not None else None, step=D(step),
                        unit=unit, pack_size=D(pack), price=D(cost), mode=mode)


@pytest.mark.parametrize(("quantity", "local_cents", "online_cents", "cheapest"), [
    (1, 10_000, 21_500, ("local",)), (11, 110_000, 116_500, ("local",)),
    (12, 120_000, 108_000, ("online",)),
])
def test_whole_lot_discount_changes_decision_at_twelve(quantity, local_cents, online_cents, cheapest):
    tiers = (tier(1, 11, 95), tier(12, None, 80))
    result = run([("a", quantity)], [offer("a", 100), offer("a", tiers, key=WEB)], [local(), web(12_000)])
    plans = modes(result)
    assert plans["local"].best.total_cents == local_cents
    assert plans["online"].best.total_cents == online_cents
    # За 11 одна доставка дорожча за суму всіх поштучних знижок навіть у змішаному кошику.
    assert result.cheapest == cheapest
    if quantity == 11:
        extra, = plans["online"].alternatives
        assert (extra.lines[0].quantity, extra.excess[0].quantity, extra.total_cents,
                extra.extra_vs_exact_cents) == (12, 1, 108_000, -8_500)
        assert extra.savings_vs_local_cents is None
    if quantity == 12:
        assert plans["online"].best.total_per_unit_cents == 9_000
        assert plans["online"].best.savings_vs_local_cents == 12_000
        line, = basket_payload(result)["modes"][1]["best"]["lines"]
        assert line["quantity_tier"]["minimum"] == "12"
        assert line["price_per_sale"] == "80"


def test_bulk_only_offer_is_a_separate_alternative_with_full_surcharge():
    offers = [offer("a", 100), offer("a", (tier(12, None, 80),), key=WEB)]
    result = run([("a", 11)], offers, [local(), web(16_000)])
    online = modes(result)["online"]
    assert result.cheapest == ("local",) and online.best is None
    alternative, = online.alternatives
    assert (alternative.excess[0].quantity, alternative.total_cents, alternative.extra_vs_exact_cents) == (1, 112_000, 2_000)
    assert alternative.savings_vs_local_cents is None


def test_incremental_rate_is_not_applied_to_the_first_eleven():
    tiers = (tier(1, 11, 95, mode="incremental"), tier(12, 20, 80, mode="incremental"))
    result = run([("a", 12)], [offer("a", tiers, key=WEB)], [web(12_000)])
    assert modes(result)["online"].best.total_cents == (11 * 95 + 80 + 120) * 100
    assert not modes(result)["online"].alternatives


def test_online_history_does_not_round_package_quantities_or_apply_next_tier_retroactively():
    pack = {"pack": ".750", "step": ".750", "unit": "kg", "mode": "incremental"}
    tiers = (tier(".750", "1.500", 100, **pack), tier("2.250", None, 60, **pack))
    assert tier_subtotal_cents(tiers, D("2.250"), "kg") == 26000
    assert tier_subtotal_cents(tiers, D("2.200"), "kg") is None
    assert tier_subtotal_cents(tiers, D(3), "piece") is None


def test_mixed_basket_recalculates_combined_and_split_orders():
    result = run([("a", 1), ("b", 1)], [offer("a", 100), offer("b", 300), offer("a", 160, key=WEB),
                                        offer("b", 150, key=WEB)], [local(), web(6_000)])
    plans = modes(result)
    assert [plans[mode].best.total_cents for mode in ("local", "online", "mixed")] == [40_000, 37_000, 31_000]
    mixed = plans["mixed"].best
    assert mixed.savings_vs_local_cents == 9_000
    assert [(line.item_id, line.order) for line in mixed.lines] == [("a", SHOP), ("b", WEB)]
    assert result.cheapest == ("mixed",)


def test_a_single_need_can_be_split_between_channels_or_sellers():
    basket = [("a", 4)]
    nearby = offer("a", 100, stock="2")
    first = offer("a", 60, key=WEB, stock="2")
    second = offer("a", 80, key=OTHER, stock="2")
    result = run(basket, [nearby, first, second], [local(), web(3_000), web(1_000, key=OTHER)])
    plans = modes(result)
    assert [(line.order, line.quantity) for line in plans["online"].best.lines] == [(WEB, 2), (OTHER, 2)]
    assert plans["online"].best.total_cents == 32_000
    assert [(line.order, line.quantity) for line in plans["mixed"].best.lines] == [(SHOP, 1), (WEB, 2), (OTHER, 1)]
    assert plans["mixed"].best.total_cents == (100 + 2 * 60 + 80 + 30 + 10) * 100
    assert plans["local"].missing[0].quantity == 2
    assert plans["online"].best.savings_vs_local_cents is None
    limited = run(basket, [nearby, first, second], [local(), web(3_000), web(1_000, key=OTHER)],
                  limits=SearchLimits(max_online_orders=1))
    assert modes(limited)["online"].best is None
    assert modes(limited)["mixed"].best.total_cents == (2 * 100 + 2 * 60 + 30) * 100
    assert limited.cheapest == ("mixed",)


@pytest.mark.parametrize(("orders", "second_key", "second_shipment", "second_price", "total"), [
    (lambda: [web(shipments=(shipment(rates=(rate(7_000, free_from_cents=100_000),)),))], WEB, "ship", "500", 100_000),
    (lambda: [web(shipments=(shipment(rates=(rate(7_000, free_from_cents=100_000),)),))], WEB, "ship", "499.99", 106_999),
    (lambda: [web(shipments=(shipment(rates=(rate(7_000, free_from_cents=100_000),)),)),
              web(key=OTHER, shipments=(shipment(rates=(rate(7_000, free_from_cents=100_000),)),))],
     OTHER, "ship", "500", 114_000),
    (lambda: [web(shipments=(shipment(rates=(rate(7_000, free_from_cents=100_001),)),
                             shipment("ship2", rates=(rate(7_000, free_from_cents=100_001),))))],
     WEB, "ship2", "500", 114_000),
])
def test_free_delivery_threshold_and_confirmed_consolidation(orders, second_key, second_shipment, second_price, total):
    result = run([("a", 1), ("b", 1)], [offer("a", 500, key=WEB),
                                        offer("b", second_price, key=second_key, shipment_id=second_shipment)], orders())
    assert modes(result)["online"].best.total_cents == total


def test_line_order_shipment_pickup_and_travel_charged_at_own_level():
    offers = [offer("a", 100, fee_cents=100), offer("b", 100, fee_cents=200),
              offer("a", 90, key=WEB, fee_cents=50), offer("b", 90, key=WEB, fee_cents=50)]
    orders = [local(pickup_cents=500, travel_cents=1_000),
              web(fee_cents=250, shipments=(shipment(rates=(rate(4_000),), fee_cents=300),))]
    plans = modes(run([("a", 1), ("b", 1)], offers, orders))
    assert plans["local"].best.total_cents == 21_800
    assert plans["local"].best.orders[0].pickup_cents == 500
    online = plans["online"].best
    assert (online.total_cents, online.known_fee_cents, online.known_delivery_cents) == (22_650, 650, 4_000)
    assert online.orders[0].shipments[0].fee_cents == 300


def test_percentage_commissions_and_threshold_can_be_based_on_separate_shipments():
    first = shipment(rates=(rate(7_000, free_from_cents=100_000, free_from_scope="shipment"),),
                     fee_cents=FeeRule(fixed_cents=200, basis_points=100))
    second = shipment("ship2", rates=(rate(7_000, free_from_cents=100_000, free_from_scope="order"),),
                      fee_cents=FeeRule(fixed_cents=200, basis_points=100))
    offers = [offer("a", 600, key=WEB, fee_cents=FeeRule(basis_points=100)),
              offer("b", 400, key=WEB, shipment_id="ship2")]
    order = web(fee_cents=FeeRule(basis_points=250), shipments=(first, second))
    result = modes(run([("a", 1), ("b", 1)], offers, [order]))["online"].best
    assert [part.delivery_cents for part in result.orders[0].shipments] == [7_000, 0]
    assert [part.fee_cents for part in result.orders[0].shipments] == [800, 600]
    assert result.total_cents == 111_500


def test_mixed_basket_recomputes_the_pickup_threshold_without_double_counting():
    offers = [offer("a", 100), offer("b", 100), offer("a", 50, key=WEB)]
    orders = [local(pickup_cents=500, free_pickup_from_cents=20_000), web()]
    plans = modes(run([("a", 1), ("b", 1)], offers, orders))
    assert plans["local"].best.total_cents == 20_000
    assert plans["mixed"].best.total_cents == 15_500


def test_a_basket_does_not_add_filler_for_free_delivery_or_minimum_order():
    order = web(minimum_cents=10_000, shipments=(shipment(rates=(rate(100, free_from_cents=20_000),)),))
    result = run([("a", 1)], [offer("a", 90, key=WEB), offer("unrequested", 20, key=WEB)], [order])
    assert modes(result)["online"].best is None
    assert not modes(result)["online"].alternatives
    qualified = run([("a", 1)], [offer("a", 100, key=WEB)], [order])
    assert modes(qualified)["online"].best.total_cents == 10_100
    assert not modes(qualified)["online"].alternatives


def test_pack_content_and_scale_are_not_the_sale_quantity():
    bags = BasketPrice(price=D(32), unit="kg", pack_size=D("0.4"))
    sold_by_weight = BasketPrice(price=D(105), unit="kg", step=D("0.01"))
    exact = run([("a", "0.8", "kg")], [offer("a", bags), offer("a", sold_by_weight, key=WEB, weighted=True)],
                [local(), web()])
    plan = modes(exact)["local"].best
    assert (plan.lines[0].quantity, plan.lines[0].sale_quantity, plan.total_cents) == (D("0.8"), 2, 6_400)
    result = run([("a", "0.7", "kg")], [offer("a", bags), offer("a", sold_by_weight, key=WEB, weighted=True)],
                 [local(), web()])
    plans = modes(result)
    assert plans["local"].best is None
    assert plans["local"].alternatives[0].excess[0].quantity == D("0.1")
    assert plans["online"].best.total_cents == 7_350
    assert plans["mixed"].best.total_cents == 6_350
    assert result.cheapest == ("mixed",)


def test_step_maximum_and_stock_apply_to_the_allocated_quantity():
    tiers = (tier(4, 8, 60, pack=2, step=4), tier(10, 12, 45, pack=2, step=2))
    offers = [offer("a", tiers, key=WEB, stock="10"), offer("a", 60)]
    orders = [local(), web()]
    six = modes(run([("a", 6)], offers, orders))["online"]
    assert six.best is None
    assert (six.alternatives[0].lines[0].quantity, six.alternatives[0].total_cents) == (10, 22_500)
    ten = modes(run([("a", 10)], offers, orders))["online"].best
    assert (ten.total_cents, ten.lines[0].sale_quantity) == (22_500, 5)
    assert modes(run([("a", 12)], offers, orders))["online"].best is None


@pytest.mark.parametrize("changes", [{"new": False}, {"complete": False}, {"confirmed_match": False}, {"stock": None},
                                     {"checked_at": NOW - timedelta(hours=24)}, {"valid_from": NOW + timedelta(seconds=1)},
                                     {"valid_until": NOW}])
def test_unverified_unavailable_and_stale_offers_cannot_replace_local(changes):
    candidate = offer("a", 1, key=WEB, **changes)
    result = run([("a", 2), ("b", 1)], [offer("a", 100), offer("b", 15), candidate], [local(), web()])
    assert result.cheapest == ("local",)
    assert [(item.item_id, item.quantity) for item in modes(result)["online"].missing] == [("a", 2), ("b", 1)]


def test_delivery_deadline_is_inclusive_and_applies_to_every_used_shipment():
    deadline = NOW + timedelta(days=1)
    candidates = [offer("a", 10, key=WEB), offer("b", 10, key=WEB, shipment_id="ship2")]
    left = shipment(rates=(rate(0),), receives_at=deadline)
    right = shipment("ship2", rates=(rate(0),), receives_at=deadline + timedelta(seconds=1))
    needs = [("a", 1), ("b", 1)]
    late = modes(run(needs, candidates, [web(shipments=(left, right))], receive_by=deadline))["online"]
    assert [item.item_id for item in late.missing] == ["b"]
    timely = run(needs, candidates, [web(shipments=(left, replace(right, receives_at=deadline)))], receive_by=deadline)
    assert modes(timely)["online"].best.receives_at == deadline
    unknown = run(needs, candidates, [web(shipments=(left, replace(right, receives_at=None)))], receive_by=deadline)
    assert modes(unknown)["online"].best is None


def test_search_cap_labels_checked_results_without_discarding_a_complete_plan():
    result = run([("a", 3)], [offer("a", 100), offer("a", 10, key=WEB)], [local(), web()],
                 limits=SearchLimits(steps=1))
    assert result.search_limited
    assert modes(result)["local"].best.total_cents == 30_000
    assert result.notice == "Найдешевше з перевірених"


def test_input_limit_stops_consuming_a_large_iterable():
    needs = (BasketNeed(str(index), D(1)) for index in range(100))
    with pytest.raises(ValueError, match="basket_size_limit"):
        compare_basket(needs, [], [], now=NOW)
    assert next(needs).item_id == "65"


def test_unpriced_cheaper_shelf_total_does_not_win():
    result = run([("a", 1)], [offer("a", 1_000), offer("a", 920, key=WEB)], [local(), web(8_000, fee_cents=2_000)])
    assert result.cheapest == ("local",)
    online = modes(result)["online"].best
    assert (online.total_cents, online.savings_vs_local_cents) == (102_000, -2_000)


@pytest.mark.parametrize(("entered", "cheapest", "savings"), [
    (4_000, ("online",), 2_000), (6_000, ("local", "online"), 0), (8_000, ("local",), -2_000),
])
def test_manual_tariff_below_at_and_above_break_even(entered, cheapest, savings):
    data = [("a", 1)], [offer("a", 1_000), offer("a", 920, key=WEB)], [local(), web(None, fee_cents=2_000)]
    pending = run(*data)
    assert pending.cheapest == ()
    unpriced = modes(pending)["online"].unpriced
    assert unpriced.break_even_delivery_cents == 6_000
    payload = basket_payload(pending)
    assert payload["modes"][1]["unpriced"]["break_even_notice"] == "Онлайн дешевше, якщо доставка менша за 60 грн"
    assert CHECKOUT.destination not in json.dumps(payload, ensure_ascii=False)
    estimate = ManualDelivery(unpriced.manual_binding, entered, NOW + timedelta(hours=1))
    manual = run(*data, manual_delivery=estimate)
    assert manual.cheapest == cheapest
    assert manual.manual_applied
    assert manual.estimated == ("online" in cheapest)
    online = modes(manual)["online"].best
    assert (online.manual_delivery_cents, online.savings_vs_local_cents) == (entered, savings)


@pytest.mark.parametrize(("local_price", "limit"), [(940, 0), (930, -1_000)])
def test_zero_and_negative_break_even_remain_signed(local_price, limit):
    data = [("a", 1)], [offer("a", local_price), offer("a", 920, key=WEB)], [local(), web(None, fee_cents=2_000)]
    pending = run(*data)
    unpriced = modes(pending)["online"].unpriced
    assert unpriced.break_even_delivery_cents == limit
    estimate = ManualDelivery(unpriced.manual_binding, 0, NOW + timedelta(hours=1))
    assert run(*data, manual_delivery=estimate).cheapest == (("local", "online") if limit == 0 else ("local",))


def test_multiple_unknown_deliveries_share_one_manual_amount_and_known_is_subtracted():
    orders = [local(), web(fee_cents=2_000, shipments=(shipment(rates=(rate(1_000),)),
                                                     shipment("unknown1"), shipment("unknown2")))]
    needs = [("a", 1), ("b", 1), ("c", 1)]
    candidates = [offer(item, 400) for item in "abc"] + [offer(item, 300, key=WEB, shipment_id=sid)
                                                         for item, sid in zip("abc", ("ship", "unknown1", "unknown2"))]
    # Mixed modes have unknown alternatives too, but the online estimate is still computed and exposed.
    pending = modes(run(needs, candidates, orders))["online"].unpriced
    assert (pending.unknown_deliveries, pending.break_even_delivery_cents) == (2, 27_000)
    manual = ManualDelivery(pending.manual_binding, 5_000, NOW + timedelta(hours=1))
    result = modes(run(needs, candidates, orders, manual_delivery=manual))["online"].best
    assert (result.known_delivery_cents, result.manual_delivery_cents, result.total_cents) == (1_000, 5_000, 98_000)


@pytest.mark.parametrize("target", ["line", "order", "shipment"])
def test_unknown_other_fees_prevent_manual_and_a_false_break_even(target):
    candidate = offer("a", 920, key=WEB, fee_cents=None if target == "line" else 0)
    order = web(shipments=(shipment(fee_cents=None if target == "shipment" else 0),),
                fee_cents=None if target == "order" else 0)
    result = run([("a", 1)], [offer("a", 1_000), candidate], [local(), order])
    option = modes(result)["online"].unpriced
    assert option.unknown_fees and option.total_cents is None
    assert option.break_even_delivery_cents is None and option.manual_binding is None
    assert result.cheapest == ()


def test_manual_estimate_never_transfers_to_other_conditions():
    needs = [("a", 1)]
    candidates = [offer("a", 1_000), offer("a", 920, key=WEB)]
    orders = [local(), web(None)]
    binding = modes(run(needs, candidates, orders))["online"].unpriced.manual_binding
    estimate = ManualDelivery(binding, 4_000, NOW + timedelta(hours=1))
    for changes in ({"destination": "інший пункт"}, {"method": "кур'єр"}, {"payment": "післяплата"}):
        assert not run(needs, candidates, orders, checkout=replace(CHECKOUT, **changes),
                       manual_delivery=estimate).manual_applied
    assert not run([("a", 2)], candidates, orders, manual_delivery=estimate).manual_applied
    assert not run(needs, [candidates[0], replace(candidates[1], order=OTHER)], [local(), web(None, key=OTHER)],
                   manual_delivery=estimate).manual_applied
    assert not run(needs, [candidates[0], replace(candidates[1], revision="new dimensions")], orders,
                   manual_delivery=estimate).manual_applied
    assert not run(needs, candidates, orders, now=estimate.valid_until, manual_delivery=estimate).manual_applied


def test_changed_requested_quantity_invalidates_manual_even_for_same_surplus_order():
    offers = [offer("a", (tier(12, None, 80),), key=WEB)]
    orders = [web(None)]
    extra, = modes(run([("a", 11)], offers, orders))["online"].alternatives
    assert extra.lines[0].quantity == 12
    estimate = ManualDelivery(extra.manual_binding, 4_000, NOW + timedelta(hours=1))
    assert run([("a", 11)], offers, orders, manual_delivery=estimate).manual_applied
    assert not run([("a", 10)], offers, orders, manual_delivery=estimate).manual_applied


def test_exact_quote_is_bound_to_all_order_lines_context_revision_and_validity():
    flexible = rate(8_000, source="flat")
    exact = rate(4_000, source="quote",
                 quoted_lines=(QuoteLine("b", D(1), "ship"), QuoteLine("a", D(1), "ship", "v1")))
    order = web(shipments=(shipment(rates=(flexible, exact)),))
    candidates = [offer("a", 100, key=WEB, revision="v1"), offer("b", 150, key=WEB)]
    option = modes(run([("a", 1), ("b", 1)], candidates, [order]))["online"].best
    assert (option.total_cents, option.orders[0].shipments[0].rate_source) == (29_000, "quote")
    different = modes(run([("a", 2), ("b", 1)], candidates, [order]))["online"].best
    assert (different.total_cents, different.orders[0].shipments[0].rate_source) == (43_000, "flat")
    changed = [replace(candidates[0], revision="v2"), candidates[1]]
    assert modes(run([("a", 1), ("b", 1)], changed, [order]))["online"].best.total_cents == 33_000
    separate = replace(order, shipments=(*order.shipments, shipment("ship2", rates=(rate(2_000),))))
    changed = [candidates[0], replace(candidates[1], shipment_id="ship2")]
    assert modes(run([("a", 1), ("b", 1)], changed, [separate]))["online"].best.total_cents == 35_000
    assert modes(run([("a", 1), ("b", 1)], candidates, [order], now=exact.valid_until))["online"].unpriced
    assert modes(run([("a", 1), ("b", 1)], candidates, [order], checkout=replace(CHECKOUT, payment="cash")))["online"].unpriced
