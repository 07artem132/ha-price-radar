from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import product
from threading import Event

import pytest

from price_radar.app.clock import ManualClock
from price_radar.app.recipe_optimizer import (
    RecipeBudget,
    RecipeDemand,
    RecipeSale,
    RecipeStore,
    optimize_recipe_batch,
    optimize_recipes,
)


A = ("a", "1")
B = ("b", "2")


def sale(sku, price, *, store=A, **kwargs):
    return RecipeSale((*store, sku), Decimal(price), **kwargs)


def demand(quantity, unit, ingredient, *sales, group="g"):
    return RecipeDemand(group, ingredient, Fraction(quantity), unit, tuple(s.key for s in sales))


def optimize(demands, sales, *, stores=None, **kwargs):
    return optimize_recipes(demands, sales, stores or (RecipeStore(A),), **kwargs)


def test_garlic_reference_and_actual_content():
    head = sale("head", 20, sale_kind="piece", pack_count=1, pack_unit="head")
    actual = sale("head", 20, sale_kind="piece", pack_count=1, pack_unit="head", size_value=8, size_unit="clove")
    for option, used, leftover, approximate in [(head, 200, 9, True), (actual, 250, 7, False)]:
        chosen = optimize((demand(1, "clove", "часник", option),), (option,)).combined.require_selection()
        group, = chosen.groups
        line, = group.purchases
        assert chosen.checkout_cents == 2000
        assert (group.used_cents, group.leftover, line.quantity, line.approximate) == (used, leftover, 1, approximate)
    shared = optimize((demand(5, "clove", "часник", head),), (head,)).combined.require_selection()
    assert (shared.checkout_cents, shared.groups[0].leftover) == (2000, 5)


def test_net_and_unknown_packaging():
    net = sale("net", 25, sale_kind="packaged", size_value=500, size_unit="g")
    unknown = sale("unknown", 1, sale_kind="unknown", size_value=100, size_unit="g")
    chosen = optimize((demand(600, "g", "цибуля", net, unknown),), (net, unknown)).combined.require_selection()
    group, = chosen.groups
    line, = group.purchases
    assert (line.key, line.quantity, chosen.checkout_cents, group.used_cents, group.leftover) == (
        net.key, 2, 5000, 3000, 400,
    )


def test_count_beats_reference_conversion_of_actual_pack_weight():
    carrots = sale("bag", 35, sale_kind="packaged", pack_count=8, size_value=500, size_unit="g")
    chosen = optimize((demand(6, "pcs", "морква", carrots),), (carrots,)).combined.require_selection()
    group, = chosen.groups
    assert (chosen.checkout_cents, group.used_cents, group.leftover) == (3500, 2625, 2)
    assert not group.purchases[0].approximate


def test_actual_bunch_and_divisible_weight():
    bunch = sale("bunch", 15, sale_kind="piece", pack_count=1, pack_unit="bunch", size_value=50, size_unit="g")
    weight = sale("bulk", 500, sale_kind="weighted")
    chosen = optimize((demand(20, "g", "кріп", bunch, weight),), (bunch, weight)).combined.require_selection()
    line, = chosen.groups[0].purchases
    assert (line.key, line.quantity, line.sale_unit, chosen.checkout_cents) == (weight.key, Fraction(1, 50), "kg", 1000)
    pack_only = optimize((demand(20, "g", "кріп", bunch),), (bunch,)).combined.require_selection()
    assert (pack_only.groups[0].leftover, pack_only.groups[0].used_cents) == (30, 600)


@pytest.mark.parametrize(("q", "unit", "overrides", "weight", "cost", "used", "extra"), [
    (150, "g", None, Fraction(24, 100), 960, 600, 90),
    (2, "pcs", None, Fraction(24, 100), 960, 960, 0),
    (2, "pcs", {"морква": 150}, Fraction(3, 10), 1200, 1200, 0),
    (150, "g", {"морква": 150}, Fraction(3, 20), 600, 600, 0),
])
def test_whole_weight_is_billed_by_kg(q, unit, overrides, weight, cost, used, extra):
    carrot = sale("carrot", 40, sale_kind="weighted", whole_unit="pcs")
    result = optimize((demand(q, unit, "морква", carrot),), (carrot,), produce_weight_overrides=overrides)
    chosen = result.combined.require_selection()
    group, = chosen.groups
    line, = group.purchases
    assert (line.quantity, line.sale_unit, line.whole_count) == (weight, "kg", 1 if cost == 600 else 2)
    assert line.approximate and line.reference_weight
    assert (chosen.checkout_cents, group.used_cents, group.leftover) == (cost, used, extra)


def eggs():
    sizes_prices = ((1, 7), (6, 36), (10, 50), (20, 90), (30, 140))
    return tuple(sale(str(n), price, sale_kind="piece" if n == 1 else "packaged", pack_count=n)
                 for n, price in sizes_prices)


@pytest.mark.parametrize(("n", "pieces", "pantry", "criterion", "order", "checkout", "used", "extra"), [
    (1, True, False, "checkout", {"1": 1}, 700, 700, 0),
    (1, False, False, "checkout", {"6": 1}, 3600, 600, 5),
    (12, True, False, "checkout", {"1": 2, "10": 1}, 6400, 6400, 0),
    (12, True, True, "unit_with_pantry", {"20": 1}, 9000, 5400, 8),
    (12, True, False, "unit_with_pantry", {"1": 2, "10": 1}, 6400, 6400, 0),
])
def test_egg_pack_choices(n, pieces, pantry, criterion, order, checkout, used, extra):
    options = eggs() if pieces else eggs()[1:]
    chosen = optimize((demand(n, "pcs", "яйце", *options),), options,
                      pantry_enabled=pantry, criterion=criterion).combined.require_selection()
    group, = chosen.groups
    assert {line.key[2]: line.quantity for line in group.purchases} == order
    assert (chosen.checkout_cents, group.used_cents, group.leftover) == (checkout, used, extra)


def test_partial_checkout_and_used_are_known_parts():
    option = sale("egg", 7, sale_kind="piece", pack_count=1, stock_qty=8)
    absent = sale("unavailable", 1, sale_kind="piece", pack_count=1, stock_qty=0)
    chosen = optimize((demand(12, "pcs", "яйце", option), demand(2, "pcs", "яйце", absent, group="other")),
                      (option, absent)).combined.require_selection()
    assert not chosen.complete
    assert (chosen.checkout_cents, chosen.used_cents) == (5600, 5600)
    first, second = chosen.groups
    assert (first.shortage, second.shortage, second.used_cents) == (4, 2, None)


def exhaustive(needs, options, fees, unit):
    """Незалежний повний перебір малих цілих наборів, включно з кроками по 1 г ваги."""
    best = None
    for states in product(*(product(*(range(cap + 1) for _, _, _, _, cap, _ in row)) for row in options)):
        stocks, totals = {}, {}
        used = extra = fraction = Fraction(0)
        full = partial = 0
        for need, state, row in zip(needs, states, options, strict=True):
            amount = cost = 0
            for n, (sku, shop, size, price, cap, indivisible) in zip(state, row, strict=True):
                if not n:
                    continue
                stocks[sku] = stocks.get(sku, 0) + n
                if stocks[sku] > cap:
                    break
                totals[shop] = totals.get(shop, 0) + n * price
                amount += n * size
                cost += n * price
            else:
                if any(n and (amount - size >= need if whole else amount > need)
                       for n, (_, _, size, _, _, whole) in zip(state, row, strict=True)):
                    break
                full += amount >= need
                partial += 0 < amount < need
                fraction += Fraction(min(amount, need), need)
                extra += max(amount - need, 0)
                used += Fraction(cost * min(amount, need), amount) if amount else 0
                continue
            break
        else:
            fees_total = sum(fee for shop, (fee, threshold) in fees.items()
                             if shop in totals and totals[shop] < threshold)
            checkout = sum(totals.values()) + fees_total
            order = (-full, -partial, -fraction, used + fees_total if unit else checkout, checkout, extra)
            if best is None or order < best:
                best = order
    return best


@pytest.mark.parametrize("n", range(1, 15))
@pytest.mark.parametrize("unit", [False, True])
def test_egg_choices_against_exhaustive(n, unit):
    options = eggs()
    oracle = (tuple((s.key, A, s.pack_count, int(s.price * 100), n if s.pack_count == 1 else 3, True)
                    for s in options),)
    expected = exhaustive((n,), oracle, {}, unit)
    chosen = optimize((demand(n, "pcs", "яйце", *options),), options, pantry_enabled=unit,
                      criterion="unit_with_pantry" if unit else "checkout").combined.require_selection()
    assert (chosen.checkout_cents, chosen.groups[0].leftover) == expected[-2:]
    if unit:
        assert chosen.used_cents == int(expected[3] + Fraction(1, 2))


@pytest.mark.parametrize("unit", [False, True])
def test_shared_stock_mixed_weight_and_pickup_threshold_against_exhaustive(unit):
    shared = sale("shared", 2, sale_kind="packaged", size_value=4, size_unit="g", stock_qty=1)
    other = sale("other", 4, sale_kind="packaged", size_value=3, size_unit="g", stock_qty=1)
    bulk = sale("bulk", 1000, store=B, sale_kind="weighted", stock_qty=Decimal("0.006"))
    near = sale("near", 3, sale_kind="packaged", size_value=3, size_unit="g", stock_qty=1)
    options = (
        ((shared.key, A, 4, 200, 1, True), (other.key, A, 3, 400, 1, True), (bulk.key, B, 1, 100, 6, False)),
        ((shared.key, A, 4, 200, 1, True), (near.key, A, 3, 300, 1, True), (bulk.key, B, 1, 100, 6, False)),
    )
    expected = exhaustive((5, 4), options, {A: (500, 500)}, unit)
    result = optimize((demand(5, "g", "кріп", shared, other, bulk, group="first"),
                       demand(4, "g", "кріп", shared, near, bulk, group="second")),
                      (shared, other, bulk, near), stores=(RecipeStore(A, fee_cents=500, free_from_cents=500), RecipeStore(B)),
                      pantry_enabled=unit, criterion="unit_with_pantry" if unit else "checkout")
    chosen = result.combined.require_selection()
    assert chosen.complete
    assert (chosen.checkout_cents, sum(g.leftover for g in chosen.groups)) == expected[-2:]
    assert sum(line.quantity for g in chosen.groups for line in g.purchases if line.key == shared.key) == 1
    assert sum(line.quantity for g in chosen.groups for line in g.purchases if line.key == bulk.key) > 0
    assert next(row.fee_cents for row in chosen.stores if row.key == A) == 0
    assert not result.by_chain["b"].require_selection().complete


@pytest.mark.parametrize("unit", [False, True])
def test_divide_weight_at_pickup_threshold(unit):
    anchor = sale("anchor", 2, sale_kind="piece")
    near = sale("near", 1000, sale_kind="weighted")
    far = sale("far", 500, store=B, sale_kind="weighted")
    stores = (RecipeStore(A, fee_cents=1000, free_from_cents=700), RecipeStore(B))
    needs = (demand(1, "pcs", "яйце", anchor, group="anchor"), demand(10, "g", "кріп", near, far))
    chosen = optimize(needs, (anchor, near, far), stores=stores, pantry_enabled=unit,
                      criterion="unit_with_pantry" if unit else "checkout").combined.require_selection()
    expected = exhaustive((1, 10), (
        ((anchor.key, A, 1, 200, 1, True),),
        ((near.key, A, 1, 100, 10, False), (far.key, B, 1, 50, 10, False)),
    ), {A: (1000, 700)}, unit)
    assert (chosen.checkout_cents, chosen.used_cents) == (expected[-2], 950)
    assert sum(store.fee_cents for store in chosen.stores) == 0


def test_pickup_cost_is_not_part_of_used_amount_or_store_penalty():
    flour = sale("flour", 50, sale_kind="packaged", size_value=500, size_unit="g")
    salt = sale("salt", 1, store=B, sale_kind="packaged", size_value=10, size_unit="g")
    stores = (RecipeStore(A, fee_cents=1000), RecipeStore(B))
    result = optimize((demand(300, "g", "борошно", flour),), (flour,), stores=stores)
    chosen = result.combined.require_selection()
    assert (chosen.checkout_cents, chosen.used_cents, chosen.groups[0].leftover) == (6000, 3000, 200)
    result = optimize((demand(300, "g", "борошно", flour), demand(10, "g", "сіль", salt, group="salt")),
                      (flour, salt), stores=stores, store_penalty_cents=5000)
    assert (result.combined.require_selection().checkout_cents, result.combined.require_selection().used_cents) == (6100, 3100)
    assert not result.by_chain["a"].require_selection().complete


@pytest.mark.parametrize(("budget", "reason"), [
    (RecipeBudget(max_states=2), "states"),
    (RecipeBudget(max_bytes=10_000), "memory"),
])
def test_small_budgets_do_not_expose_provisional_selection(budget, reason):
    egg = sale("egg", 7, sale_kind="piece", stock_qty=20)
    result = optimize((demand(12, "pcs", "яйце", egg),), (egg,), budget=budget)
    assert result.combined.limit == reason
    assert result.combined.message == "Підбір не завершено"
    assert result.combined.selection is None
    with pytest.raises(ValueError, match="Підбір не завершено"):
        result.combined.require_selection()
    assert result.by_chain["a"].selection is None


def test_clock_and_cancellation_invalidate_entire_batch():
    clock = ManualClock(datetime(2026, 1, 1, tzinfo=UTC))
    cancel = Event()
    calls = 0

    def time_source():
        nonlocal calls
        calls += 1
        if calls == 20:
            clock.advance(timedelta(milliseconds=5))
        return clock.now().timestamp()

    options = eggs()
    needs = (demand(12, "pcs", "яйце", *options),)
    result = optimize(needs, options, budget=RecipeBudget(max_seconds=0.005), monotonic=time_source)
    assert result.combined.limit == "time"
    assert result.by_chain["a"].selection is None
    cancel.set()
    result = optimize(needs, options, cancelled=cancel.is_set)
    assert result.combined.limit == "cancelled"
    with pytest.raises(ValueError, match="Підбір не завершено"):
        result.combined.require_selection()


def test_menu_batch_discards_completed_baseline_when_deadline_passes_or_cancelled():
    clock = ManualClock(datetime(2026, 1, 1, tzinfo=UTC))
    cancelled = Event()
    egg = sale("egg", 7, sale_kind="piece")
    needs = (demand(1, "pcs", "яйце", egg),)

    def scenarios(interrupt):
        yield needs
        interrupt()
        yield needs

    for interrupt, expected in ((lambda: clock.advance(timedelta(seconds=2)), "time"),
                                (cancelled.set, "cancelled")):
        result = optimize_recipe_batch(scenarios(interrupt), (egg,), (RecipeStore(A),),
                                       monotonic=lambda: clock.now().timestamp(), cancelled=cancelled.is_set)
        assert result.limit == expected and result.selections == ()


def test_menu_batch_keeps_one_search_limit_and_accounts_for_retained_carts():
    egg = sale("egg", 7, sale_kind="piece")
    needs = (demand(1, "pcs", "яйце", egg),)
    stores = (RecipeStore(A),)
    budget = RecipeBudget(max_bytes=12_000)
    baseline = optimize_recipe_batch((needs,), (egg,), stores, budget=budget)
    assert baseline.selections[0].checkout_cents == 700
    many = optimize_recipe_batch((needs,) * 11, (egg,), stores, budget=budget)
    assert many.limit == "memory" and many.selections == ()
