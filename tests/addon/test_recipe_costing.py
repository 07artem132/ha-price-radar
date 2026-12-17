from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction

from price_radar.app.local_cart import CartSku
from price_radar.app.personal_offers import PersonalOffer
from price_radar.app.planning import PlanStore
from price_radar.app.providers.base import Offer, Store
from price_radar.app.recipe_costing import (
    BasketNeed, DishPortions, PantryStock, costing_payload, group_demands, optimizer_inputs, shared_inputs,
)
from price_radar.app.recipe_inputs import RecipeCandidate, RecipeInputs, RecipeStoreInput
from price_radar.app.recipe_optimizer import RecipeBudget, optimize_recipes
from price_radar.app.recipe_settings import RecipePolicies, recipe_policy_fields
from price_radar.app.settings import PolicyRegistry

A = Store("atb", "a", "АТБ", "A", 50.0, 30.0)
B = Store("silpo", "b", "Сільпо", "B", 51.0, 31.0)
CHAINS = (A.chain, B.chain)
POLICY = RecipePolicies(PolicyRegistry(CHAINS, {}, extra_fields=recipe_policy_fields(CHAINS))).current


def ingredient(id, product, quantity="300", unit="g", *, matched=True):
    return {"id": id, "raw": product, "product": product, "quantity": quantity, "unit": unit,
            "correspondence": {"query": product if matched else None, "source": "automatic" if matched else "unresolved", "choices": []}}


def dish(id, *rows):
    return {"id": id, "servings": "4", "ingredients": rows}


def offer(now, store, key, title, price, size, **extra):
    return Offer(store.chain, store.store_id, "store", key, title, Decimal(price), "https://example.org/item",
                 "in_stock", now, sale_kind="packaged", size_value=Decimal(size), size_unit="g", **extra)


def row(now, item, store, offers=(), *, reasons=(), status="complete"):
    return RecipeStoreInput(item, store, status, frozenset(reasons),
                            tuple(RecipeCandidate.from_offer(o, now) for o in offers))


def snapshot(now, shops, rows, *, state="complete"):
    return RecipeInputs(now, tuple(rows), tuple(shops), state, now + timedelta(hours=24), None, (), (), (), ())


def solve(groups, needs, inputs, *, round_packages=True, **kwargs):
    compared = optimize_recipes(*optimizer_inputs(groups, inputs), **kwargs)
    all_stores = costing_payload(groups, needs, inputs, compared.combined, chain=None, round_packages=round_packages)
    by_chain = {chain: costing_payload(groups, needs, inputs, choice, chain=chain, round_packages=round_packages)
                for chain, choice in compared.by_chain.items()}
    return all_stores, by_chain


def test_exact_cart_sku_covers_recipe_before_pantry_and_respects_store_scope(clock):
    now = clock.now()
    portions = (DishPortions("r", 4), DishPortions("s", 4))
    recipes = (dish("r", ingredient("flour-r", "борошно", "200")),
               dish("s", ingredient("flour-s", "борошно", "100")))
    fixed = CartSku("fixed", A.chain, A.store_id, "atb:fixed", "Борошно 250 г", Decimal(1), "pack")
    reserved = offer(now, A, "fixed", fixed.title, 25, 250, stock_qty=Decimal(1))
    other = offer(now, B, "alternate", "Борошно 250 г", 10, 250)
    a = PlanStore(A, 1, "https://example.org", Decimal(2), Decimal(25))
    b = PlanStore(B, 1, "https://example.org")
    pantry = (PantryStock("борошно", "борошно", Fraction(100), "g", 100),)
    policy = replace(POLICY, pantry_enabled=True)

    def calculate(locked):
        source = snapshot(now, (a, b), (row(now, "basket:fixed", A, (locked,)),
                                       row(now, "борошно", A, (locked,)), row(now, "борошно", B, (other,))))
        groups, chains, grouped, args, chain_demands = shared_inputs(
            recipes, portions, (), (fixed,), policy, pantry, source, 2)
        comparison = optimize_recipes(*args, chain_demands=chain_demands)
        return (costing_payload(groups, portions, grouped, comparison.combined, chain=None, round_packages=True),
                costing_payload(chains[B.chain], portions, grouped, comparison.by_chain[B.chain],
                                chain=B.chain, round_packages=True))

    combined, other_chain = calculate(reserved)
    assert (combined["checkout_cents"], combined["used_cents"]) == (2500, 2550)
    first, second = combined["dishes"]
    assert (first["ingredients"][0]["cart_covered"], first["ingredients"][0]["pantry"]) == ("200", "0")
    assert (second["ingredients"][0]["cart_covered"], second["ingredients"][0]["pantry"]) == ("50", "50")
    assert [first["checkout_cents"], second["checkout_cents"], combined["basket"]["checkout_cents"]] == [2000, 500, 0]
    chosen, = [p for group in combined["groups"] for p in group["purchases"]]
    assert (chosen["product_key"], chosen["store_id"], chosen["quantity"]) == (fixed.product_key, A.store_id, "1")
    assert other_chain["checkout_cents"] == 1000
    assert "fixed_unavailable" in other_chain["reasons"] and not other_chain["checkout_complete"]

    changed_unit, _ = calculate(replace(reserved, sale_kind="weighted"))
    assert "fixed_unavailable" in changed_unit["reasons"]
    assert changed_unit["dishes"][0]["ingredients"][0]["cart_covered"] == "0"
    assert all(not group["purchases"] for group in changed_unit["groups"] if "fixed" in group)


def test_personal_price_and_store_penalty_do_not_change_actual_checkout(clock):
    now = clock.now()
    needs = (DishPortions("r", 4),)
    recipe = dish("r", ingredient("f", "борошно"), ingredient("s", "цукор"))
    groups = group_demands((recipe,), needs, (), POLICY)
    automatic = PersonalOffer("personal", Decimal(40), True)
    coupon = PersonalOffer("coupon", Decimal(20), False, "Після активації")
    public = offer(now, B, "s", "Цукор 300 г", 60, 300)
    personal = replace(public, personal=(coupon, automatic))
    shops = (PlanStore(A, 0.5, "https://example.org"), PlanStore(B, 8, "https://example.org"))
    rows = [row(now, "f", A, (offer(now, A, "f", "Борошно 300 г", 50, 300),)),
            row(now, "s", A, (offer(now, A, "s", "Цукор 300 г", 80, 300),)),
            row(now, "f", B, (offer(now, B, "f", "Борошно 300 г", 90, 300),)),
            row(now, "s", B, (personal,))]
    inputs = snapshot(now, shops, rows)
    best, chains = solve(groups, needs, inputs, store_penalty_cents=3000)
    assert {name: chain["checkout_cents"] for name, chain in chains.items()} == {"atb": 13000, "silpo": 13000}
    assert (best["checkout_cents"], best["used_cents"]) == (9000, 9000)
    sweet, = best["groups"][1]["purchases"]
    assert (sweet["price_cents"], sweet["public_price_cents"], sweet["personal"]["kind"]) == (4000, 6000, "personal")
    assert [store["distance_km"] for store in best["stores"]] == [0.5, 8]
    limited, _ = solve(groups, needs, inputs, max_stores=1, store_penalty_cents=3000)
    assert limited["checkout_cents"] == 13000 and [s["chain"] for s in limited["stores"]] == ["atb"]
    inputs = replace(inputs, rows=(*rows[:-1], row(now, "s", B, (public,))))
    logged_out, _ = solve(groups, needs, inputs, store_penalty_cents=3000)
    assert logged_out["checkout_cents"] == 13000 and logged_out["stores"][0]["chain"] == "atb"


def test_fee_only_in_checkout_and_largest_remainder_keeps_cents(clock):
    now = clock.now()
    needs = (DishPortions("r", 4),)
    recipes = (dish("r", ingredient("f", "борошно")),)
    shops = (PlanStore(A, 1, "https://example.org", Decimal(10), Decimal(100)),)
    flour = offer(now, A, "f", "Борошно 500 г", 50, 500)
    inputs = snapshot(now, shops, (row(now, "f", A, (flour,)),))
    groups = group_demands(recipes, needs, (), POLICY)
    cart, _ = solve(groups, needs, inputs, round_packages=False)
    assert (cart["checkout_cents"], cart["used_cents"], cart["leading"]) == (6000, 3000, "used")
    recipe, = cart["dishes"]
    assert (recipe["checkout_per_serving_cents"], recipe["used_per_serving_cents"]) == (1500, 750)
    actual, = cart["groups"]
    assert actual["leftover"] == "200" and actual["purchases"][0]["quantity"] == "1"

    shops = (replace(shops[0], fee=Decimal("0.01")),)
    inputs = snapshot(now, shops, (row(now, "z", A, (replace(flour, price=Decimal("5.01")),)),))
    needs = (DishPortions("r", 4), DishPortions("q", 4))
    groups = group_demands((dish("r", ingredient("z", "борошно", "100")), dish("q", ingredient("a", "борошно", "100"))),
                           needs, (BasketNeed("b", "борошно", "борошно", Fraction(100), "g"),), POLICY)
    cart, _ = solve(groups, needs, inputs)
    assert cart["checkout_cents"] == 502 and cart["used_cents"] == 301
    assert [d["checkout_cents"] for d in cart["dishes"]] == [167, 168] and cart["basket"]["checkout_cents"] == 167
    assert [d["used_cents"] for d in cart["dishes"]] == [100, 101] and cart["basket"]["used_cents"] == 100


def test_missing_stale_partial_and_unknown_home_cost_are_distinct(clock):
    now = clock.now()
    needs = (DishPortions("r", 4, have=frozenset({"home"})),)
    recipes = (dish("r", ingredient("map", "олія або масло", matched=False), ingredient("unit", "борошно", unit=None),
                    ingredient("short", "цукор", "600"), ingredient("old", "молоко"), ingredient("home", "сіль")),)
    groups = group_demands(recipes, needs, (), POLICY)
    sugar = offer(now, A, "s", "Цукор 300 г", 15, 300, stock_qty=Decimal(1))
    milk = offer(now - timedelta(hours=25), A, "m", "Молоко 300 г", 30, 300)
    shops = (PlanStore(A, 1, "https://example.org"),)
    inputs = snapshot(now, shops, (row(now, "short", A, (sugar,)), row(now, "old", A, (milk,), reasons={"stale"})))
    cart, _ = solve(groups, needs, inputs)
    assert not cart["checkout_complete"] and not cart["used_complete"] and cart["stale"]
    assert {"unknown_unit", "shortage", "stale", "unknown_home_cost", "unmatched"} <= set(cart["reasons"])
    assert (cart["checkout_cents"], cart["used_cents"], cart["covered"]) == (1500, 1500, 1)
    assert cart["groups"][2]["shortage"] == "300"
    old, = cart["groups"][3]["collection"][0]["candidates"]
    assert old["price_cents"] is None and old["seen_at"] == milk.seen_at.isoformat()
    assert cart["dishes"][0]["ingredients"][-1]["used_cents"] is None

    stopped, chains = solve(groups, needs, inputs, budget=RecipeBudget(max_bytes=1))
    assert stopped["message"] == chains["atb"]["message"] == "Підбір не завершено"
    assert stopped["checkout_cents"] is None and not stopped["checkout_complete"]


def test_home_stock_is_separate_from_checkout_and_used_once(clock):
    now = clock.now()
    needs = (DishPortions("r", 6), DishPortions("q", 4, have=frozenset({"have"})))
    recipes = (dish("r", ingredient("buy", "борошно", "200")), dish("q", ingredient("have", "борошно", "50")))
    pantry = (PantryStock("борошно", "борошно", Fraction(100), "g", 500),)
    groups = group_demands(recipes, needs, (), replace(POLICY, pantry_enabled=True), pantry)
    flour = offer(now, A, "f", "Борошно 500 г", 50, 500)
    inputs = snapshot(now, (PlanStore(A, 1, "https://example.org"),), (row(now, "buy", A, (flour,)),))
    cart, _ = solve(groups, needs, inputs)
    buy, home = cart["dishes"]
    assert cart["checkout_complete"] and not cart["used_complete"]
    assert (buy["checkout_cents"], buy["used_cents"], home["checkout_cents"], home["used_cents"]) == (5000, 2500, 0, None)
    assert buy["ingredients"][0]["quantity"] == "300" and cart["groups"][0]["needed"] == "200"
    assert home["ingredients"][0]["pantry"] == "0"


def test_nominal_weight_of_whole_carrot_is_not_the_weight_of_one_piece(clock):
    now = clock.now()
    needs = (DishPortions("r", 4),)
    shops = (PlanStore(A, 1, "https://example.org"),)
    carrot = replace(offer(now, A, "c", "Морква вагова (1 кг)", 40, 1000), sale_kind="weighted", weighted=True)
    recipes = (dish("r", ingredient("c", "морква", "150")),)
    inputs = snapshot(now, shops, (row(now, "c", A, (carrot,)),))
    groups = group_demands(recipes, needs, (), POLICY)
    cart, _ = solve(groups, needs, inputs)
    assert cart["checkout_cents"] == 960
    purchase, = cart["groups"][0]["purchases"]
    assert purchase["quantity"] == "6/25" and purchase["whole_count"] == 2 and purchase["reference_weight"]

    grated = replace(carrot, title="Морква терта 1 кг")
    inputs = replace(inputs, rows=(row(now, "c", A, (grated,)),))
    cart, _ = solve(groups, needs, inputs)
    assert cart["checkout_cents"] == 600 and cart["groups"][0]["leftover"] == "0"


def test_labelled_garlic_head_and_dill_bunch_are_sale_units(clock):
    now = clock.now()
    needs = (DishPortions("r", 4),)
    shops = (PlanStore(A, 1, "https://example.org"),)
    garlic = replace(offer(now, A, "g", "Голівка часнику, 8 зубчиків", 30, 100),
                     size_value=None, size_unit=None, sale_kind="unknown")
    dill = replace(offer(now, A, "d", "Кріп пучок", 15, 100), size_value=None, size_unit=None)
    recipes = (dish("r", ingredient("g", "часник", "3", "clove"), ingredient("d", "кріп", "2", "bunch")),)
    groups = group_demands(recipes, needs, (), POLICY)
    cart, _ = solve(groups, needs, snapshot(now, shops, (row(now, "g", A, (garlic,)), row(now, "d", A, (dill,)))))
    assert cart["checkout_cents"] == 6000 and cart["used_cents"] == 4125
    assert [group["leftover"] for group in cart["groups"]] == ["5", "0"]
