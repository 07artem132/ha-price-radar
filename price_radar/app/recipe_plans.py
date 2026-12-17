"""Підтверджений підбір рецептів у штатному сховищі планів."""

from asyncio import Semaphore, TaskGroup
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from uuid import UUID, uuid4

from .accounts.adapters import CartMode, CartRejected
from .clock import Clock
from .db import Database
from .discovery import Discovery
from .plan_inputs import _within_budget
from .planning import plan_store_payload
from .providers.base import ProviderError
from .recipe_calculator import RecipeCalculation, RecipeCalculator, recipe_revision
from .recipe_inputs import public_price_until
from .recipe_library import RecipeLibraryError
from .recipe_measures import MEASURE_VERSION, PRODUCE_WEIGHT_VERSION
from .recipe_optimizer import RecipeSelection
from .recipe_pantry import RecipePantry
from .recipe_search import RecipeSearch, RecipeSearchDisabled
from .settings import PLAN_RETENTION

_CATALOGS = (MEASURE_VERSION, PRODUCE_WEIGHT_VERSION)
_VALIDATION_BUDGET = 20


def _number(quantity: Fraction | Decimal) -> int | float:
    # Сумісність зі штатним планом: точні дроби/копійки зберігаються поряд.
    integer = int(quantity)
    return integer if quantity == integer else float(quantity)


def _uah(cents: int) -> int | float:
    return _number(Fraction(cents, 100))


def _changed(changes: list[dict]) -> CartRejected:
    return CartRejected(409, "recipe_changed", changes=changes,
                        message="Умови плану змінилися. Порівняйте дані та підтвердьте новий результат.")


def _choice(calculation: RecipeCalculation, selection: RecipeSelection, chain: str | None) -> tuple[dict, dict]:
    view = calculation.payload["combined"] if chain is None else calculation.payload["by_chain"][chain]
    groups = {group["id"]: group for group in view["groups"]}
    offers = {(row.store.chain, row.store.store_id, candidate.offer.product_key): candidate
              for row in calculation.snapshot.rows for candidate in row.candidates}
    quantities = defaultdict(Fraction)
    costs = defaultdict(int)
    sales = {}
    shortages = []
    for group in selection.groups:
        display = groups[group.key]
        if group.shortage:
            shortages.append({"query": display["query"] or display["product"], "unit": group.unit,
                              "needed": str(group.needed), "shortage": str(group.shortage),
                              "requested": {"amount": _number(group.shortage), "unit": group.unit},
                              "reason": f"Не вистачає {group.shortage} {group.unit}"})
        for purchase in group.purchases:
            if purchase.quantity > 0:
                quantities[purchase.key] += purchase.quantity
                costs[purchase.key] += purchase.cost_cents
                sales[purchase.key] = purchase

    items = defaultdict(list)
    evidence = defaultdict(dict)
    for key in sorted(quantities):
        candidate = offers[key]
        offer = candidate.offer
        quantity = quantities[key]
        sale = sales[key]
        amount = _number(quantity)
        unit = "piece" if sale.sale_unit == "pack" and offer.sale_kind == "piece" else sale.sale_unit
        notes = []
        if sale.reference_weight:
            notes.append("≈ Довідкова вага")
        if candidate.personal is not None:
            notes.append("Персональна ціна")
        items[key[:2]].append({
            "product_key": key[2], "title": offer.title, "url": offer.url, "image": offer.image,
            "packs": amount, "quantity": amount, "confirmed_quantity": str(quantity), "sale_unit": unit,
            "price": _number(sale.price), "sum": _uah(costs[key]), "sum_cents": costs[key],
            "size_value": None if offer.size_value is None else _number(offer.size_value), "size_unit": offer.size_unit,
            "stock": offer.stock, "available_qty": None if offer.stock_qty is None else _number(offer.stock_qty),
            "notes": notes, "requested": {"amount": amount, "unit": "kg" if unit == "kg" else "pack"},
            "savings": None, **({"personal": True, "public_price": _number(offer.price)}
                                if candidate.personal is not None else {}),
        })
        evidence[key[0]][key[2]] = {
            "price": str(offer.price), "stock": offer.stock,
            "quantity_available": None if offer.stock_qty is None else str(offer.stock_qty),
            "sale": [offer.sale_kind, offer.pack_count, None if offer.size_value is None else str(offer.size_value),
                     offer.size_unit],
        }
    stores = {(value.store.chain, value.store.store_id): value for value in calculation.snapshot.stores}
    ordered = [{"store": plan_store_payload(stores[store.key]), "items": items[store.key],
                "fee": _uah(store.fee_cents), "sum": _uah(store.fee_cents + store.subtotal_cents)}
               for store in selection.stores]
    total_cents = sum(store.fee_cents + store.subtotal_cents for store in selection.stores)
    return {"stores": ordered, "total": _uah(total_cents), "total_cents": total_cents, "savings": 0,
            "partial": shortages, "unavailable": [], "stale": [],
            "recipe": {"chain": chain, "version": calculation.version,
                       "observed_at": calculation.payload["observed_at"],
                       "cart_revision": calculation.payload["cart_revision"], "shortages": shortages}}, dict(evidence)


class RecipePlans:
    def __init__(self, database: Database, discovery: Discovery, clock: Clock, search: RecipeSearch) -> None:
        self._database = database
        self._discovery = discovery
        self._clock = clock
        self._search = search
        self._pantry = RecipePantry(database)

    async def save(self, calculator: RecipeCalculator, data: dict) -> dict:
        chain = data.get("chain")
        allow_partial = data.get("allow_partial", False)
        if (data.keys() - {"version", "chain", "allow_partial"} or type(allow_partial) is not bool
                or chain is not None and not isinstance(chain, str)):
            raise RecipeLibraryError(400, "Некоректний запит плану", error="invalid_plan")
        settings, policy = await self._database.settings_state()
        days = self._discovery.policy.resolve(PLAN_RETENTION.key, policy["values"], settings)["value"]
        try:
            calculation, selection = await calculator.require_result(data.get("version"), chain=chain)
        except RecipeLibraryError as exc:
            if exc.status == 409:
                raise RecipeLibraryError(409, str(exc), error="recipe_changed") from None
            raise
        payload, evidence = _choice(calculation, selection, chain)
        if payload["partial"] and not allow_partial:
            raise RecipeLibraryError(409, "Підтвердьте покупки з показаною нестачею окремо.",
                                     error="shortage_confirmation_required", shortages=payload["partial"])
        now = self._clock.now()
        plan_id = uuid4()
        payload["plan_id"] = str(plan_id)
        payload["recipe"]["valid_until"] = min(calculation.snapshot.expires_at, now + timedelta(days=days)).isoformat()
        guard = {**calculation.plan_revision(), "catalogs": _CATALOGS, "offers": evidence}
        await self._database.save_plan(plan_id, {**payload, "_recipe_inputs": guard}, now)
        return payload

    async def require_pickup(self, plan_id: UUID) -> dict:
        plan = await self._database.saved_plan(plan_id, self._clock.now(), include_recipe_inputs=True)
        if plan is None or "_recipe_inputs" not in plan:
            raise RecipeLibraryError(404, "Збережений план рецепта недоступний. Створіть новий план.")
        await self._validate_revision(plan)
        return plan

    async def _validate_revision(self, plan: dict) -> None:
        now = self._clock.now
        until = datetime.fromisoformat(plan["recipe"]["valid_until"])
        guard = plan["_recipe_inputs"]
        source = guard["source"]
        try:
            generation = self._search.require_enabled()
        except RecipeSearchDisabled:
            raise CartRejected(403, "recipes_disabled") from None
        if now() >= until:
            raise _changed([{"field": "valid_until", "before": until.isoformat(), "after": now().isoformat()}])
        changes = []
        if tuple(guard["catalogs"]) != _CATALOGS:
            changes.append({"field": "measures"})
        try:
            recipes = await self._search.library.get_many(tuple(row[0] for row in guard["recipes"]))
        except RecipeLibraryError as exc:
            if exc.status != 404:
                raise
            recipes = []
        previous = tuple((rid, revision, tuple(memory)) for rid, revision, memory in guard["recipes"])
        if recipe_revision(recipes) != previous:
            changes.append({"field": "recipes"})
        for name, load in (("pantry_revision", self._pantry.revision),
                           ("cart_revision", self._database.local_cart_revision)):
            if (before := guard[name]) is not None and (after := await load()) != before:
                changes.append({"field": name, "before": before, "after": after})
        revision = await self._database.recipe_input_revision(source["keys"], source["chains"], source["queries"])
        if revision != tuple(source["revision"]):
            changes.append({"field": "sources"})
        if now() >= until:
            changes.append({"field": "valid_until", "before": until.isoformat(), "after": now().isoformat()})
        try:
            self._search.require_enabled(generation)
        except RecipeSearchDisabled:
            raise CartRejected(403, "recipes_disabled") from None
        if changes:
            raise _changed(changes)

    async def validate_cart(self, plan: dict, chain: str, _mode: CartMode | None) -> None:
        await self._validate_revision(plan)
        group = next(group for group in plan["stores"] if group["store"]["chain"] == chain and group["items"])
        store_id = group["store"]["store_id"]
        stores = await self._discovery.selected_stores(chains={chain})
        store = next((store for store in stores if store.store_id == store_id), None)
        if store is None:
            raise _changed([{"field": "store", "before": store_id}])
        provider = self._discovery.registry[chain].provider
        expected = plan["_recipe_inputs"]["offers"][chain]
        changes = []
        slots = Semaphore(4)

        async def verify(item: dict) -> None:
            key = item["product_key"]
            async with slots:
                try:
                    offer = await provider.fetch_offer(store, key.partition(":")[2])
                except (ProviderError, TimeoutError):
                    changes.append({"product_key": key, "field": "offer_unconfirmed"})
                    return
            prior = expected[key]
            if (offer is None or (offer.product_key, offer.chain, offer.store_id) != (key, chain, store_id)
                    or self._clock.now() >= public_price_until(offer)):
                changes.append({"product_key": key, "field": "offer_unconfirmed"})
                return
            quantity = Fraction(item["confirmed_quantity"])
            if offer.price != Decimal(prior["price"]):
                changes.append({"product_key": key, "field": "price", "before": prior["price"],
                                "after": str(offer.price)})
            stock = prior["quantity_available"]
            if (offer.stock not in ("in_stock", "running_out") or offer.stock != prior["stock"]
                    or (offer.stock_qty is not None and Fraction(offer.stock_qty) < quantity)
                    or (stock is not None and offer.stock_qty != Decimal(stock))):
                changes.append({"product_key": key, "field": "stock", "before": stock,
                                "after": None if offer.stock_qty is None else str(offer.stock_qty)})
            kind, count, size, unit = prior["sale"]
            if (offer.sale_kind, offer.pack_count, offer.size_value, offer.size_unit) != (
                    kind, count, None if size is None else Decimal(size), unit):
                changes.append({"product_key": key, "field": "sale"})

        async def verify_all() -> None:
            async with TaskGroup() as tasks:
                for item in group["items"]:
                    tasks.create_task(verify(item))

        if not await _within_budget(verify_all(), self._clock, _VALIDATION_BUDGET):
            changes.append({"field": "offer_unconfirmed"})
        if changes:
            raise _changed(sorted(changes, key=lambda change: (change.get("product_key", ""), change["field"])))
        await self._validate_revision(plan)
