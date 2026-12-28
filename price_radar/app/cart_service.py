"""Чернетка з актуальною публічною наявністю; читання й записи не запускають пошук."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from asyncpg import Connection, Record

from .catalog.exact_offers import ExactOffer, exact_offers
from .catalog.runs import Runs
from .clock import Clock
from .db import Database
from .discovery import Discovery
from .local_cart import (
    CART_UNITS, CartEdit, CartMutation, CartNeed, CartSkuRequest, parse_mutation, require_cart_quantity,
)
from .product_discounts import Locations
from .product_search import ProductSearch
from .settings import PRODUCTS_ENABLED, InvalidSettings


def _amount_text(quantity: Decimal) -> str:
    text = format(quantity, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _available(row: Record, fact: ExactOffer | None, now: datetime) -> bool:
    if fact is None:
        return False
    if (fact.offer is not None and fact.valid_until is not None and now < fact.valid_until
            and CART_UNITS.get(fact.offer.sale_kind) == row["unit"]):
        return True
    seen = row["search_seen_at"]
    return (seen is not None and seen <= now < row["search_expires_at"] and fact.accepts_search(seen)
            and (fact.offer is None or fact.offer.seen_at < seen))


class LocalCart:
    def __init__(self, database: Database, discovery: Discovery, clock: Clock, search: ProductSearch | None) -> None:
        self._db = database
        self._clock = clock
        self._runs = Runs(database, discovery.policy, clock)
        self._policy = discovery.policy
        self._scopes = {chain: provider.price_scope for chain, provider in discovery.registry.items()}
        self._search = search.cart_evidence if search is not None else None

    async def respond(self, body: dict | None) -> tuple[dict, int]:
        mutation = parse_mutation(body) if body is not None else None
        async with self._db.acquire() as connection, connection.transaction(
            isolation="repeatable_read" if mutation is None else "read_committed", readonly=mutation is None,
        ):
            # Записи серіалізуються до читання квитанції, ревізії та знімка.
            if mutation is not None:
                await connection.fetchval("SELECT revision FROM local_cart FOR UPDATE")
            settings, state = await self._db._settings_state(connection)
            if not self._policy.resolve(PRODUCTS_ENABLED.key, state["values"], settings)["value"]:
                raise InvalidSettings("products_disabled", status=403)
            locations = []
            if settings:
                selected = await connection.fetch("""
                    SELECT sel.chain, sel.store_id
                    FROM store_selection sel JOIN stores ref USING (chain, store_id)
                    WHERE ref.gone_at IS NULL AND sel.chain = ANY($1::text[]) ORDER BY sel.chain
                    """, [chain for chain in (settings["chains"] or self._scopes) if chain in self._scopes])
                locations = [(row["chain"], row["store_id"], self._scopes[row["chain"]]) for row in selected]
            status = 200
            rows = await self._db.local_cart_rows(connection)
            if mutation is not None:
                saved = await connection.fetchval(
                    "SELECT fingerprint FROM local_cart_receipts WHERE mutation_id = $1", mutation.id)
                if saved is not None:
                    if saved != mutation.fingerprint:
                        raise InvalidSettings("invalid_cart_mutation")
                    mutation = None
                elif rows[0]["revision"] != mutation.revision:
                    status, mutation = 409, None

            scopes = {(chain, store): scope for chain, store, scope in locations}
            requested = {(r["chain"], r["store_id"], r["product_key"], scopes[r["chain"], r["store_id"]])
                         for r in rows if (r["chain"], r["store_id"]) in scopes}
            if mutation is not None and isinstance(change := mutation.change, CartSkuRequest):
                scope = scopes.get((change.chain, change.store_id))
                if scope is None or not await connection.fetchval("""
                    SELECT true FROM products WHERE chain = $1 AND product_key = $2 FOR KEY SHARE
                    """, change.chain, change.product_key):
                    raise InvalidSettings("invalid_cart_product")
                requested.add((change.chain, change.store_id, change.product_key, scope))
            facts = await exact_offers(connection, self._runs, self._clock.now(), requested)
            if mutation is not None:
                await self._change(connection, mutation, locations, facts)
                rows = await self._db.local_cart_rows(connection)

        now = self._clock.now()
        lines = []
        for line in rows:
            if line["id"] is None:
                continue
            row = {"id": str(line["id"]), "kind": line["kind"], "quantity": _amount_text(line["quantity"]),
                   "unit": line["unit"], "title": line["title"]}
            if line["kind"] == "need":
                row["query"] = line["title"]
            else:
                key = line["chain"], line["store_id"], line["product_key"]
                row.update(chain=key[0], store_id=key[1], product_key=key[2],
                           available=_available(line, facts.get(key), now))
            lines.append(row)
        return {"cart_revision": rows[0]["revision"], "lines": lines}, status

    async def _change(self, connection: Connection, mutation: CartMutation, locations: Locations,
                      facts: dict[tuple[str, str, str], ExactOffer]) -> None:
        change = mutation.change
        revision = mutation.revision + 1
        if isinstance(change, CartNeed):
            await connection.execute("""
                INSERT INTO local_cart_lines (id, added_revision, kind, title, quantity, unit)
                VALUES ($1, $2, 'need', $3, $4, $5)
                """, UUID(change.id), revision, change.query.title, change.quantity, change.unit)
        elif isinstance(change, CartSkuRequest):
            fact = facts.get((change.chain, change.store_id, change.product_key))
            if fact is None:
                raise InvalidSettings("invalid_cart_product")
            now = self._clock.now()
            local = fact.offer
            proof = None
            if change.search_token is not None:
                proof = self._search(change, locations, now) if self._search is not None else None
                if proof is None or not fact.accepts_search(proof.seen_at):
                    raise InvalidSettings("invalid_cart_product")
                if local is not None and local.seen_at >= proof.seen_at:
                    if CART_UNITS.get(local.sale_kind) != proof.unit:
                        raise InvalidSettings("invalid_cart_product")
                    proof = None
            if proof is not None:
                title, unit = proof.title, proof.unit
            else:
                if local is None or fact.valid_until is None or now >= fact.valid_until:
                    raise InvalidSettings("invalid_cart_product")
                title, unit = local.title, CART_UNITS.get(local.sale_kind)
            if unit != change.unit:
                raise InvalidSettings("invalid_cart_product")
            require_cart_quantity(change.quantity, unit)
            await connection.execute("""
                INSERT INTO local_cart_lines (id, added_revision, kind, title, quantity, unit, chain, store_id,
                                              product_key, search_seen_at, search_expires_at)
                VALUES ($1, $2, 'sku', $3, $4, $5, $6, $7, $8, $9, $10)
                """, uuid4(), revision, title, change.quantity, unit, change.chain, change.store_id, change.product_key,
                proof.seen_at if proof is not None else None, proof.expires_at if proof is not None else None)
        elif isinstance(change, CartEdit):
            line = await connection.fetchrow("SELECT kind, unit FROM local_cart_lines WHERE id = $1", change.line_id)
            if line is None:
                raise InvalidSettings("invalid_cart_line", status=404)
            if line["kind"] == "sku":
                require_cart_quantity(change.quantity, line["unit"])
            await connection.execute("UPDATE local_cart_lines SET quantity = $2 WHERE id = $1",
                                     change.line_id, change.quantity)
        elif not await connection.fetchval("DELETE FROM local_cart_lines WHERE id = $1 RETURNING true", change):
            raise InvalidSettings("invalid_cart_line", status=404)
        await connection.execute("UPDATE local_cart SET revision = $1", revision)
        await connection.execute("INSERT INTO local_cart_receipts (mutation_id, fingerprint) VALUES ($1, $2)",
                                 mutation.id, mutation.fingerprint)
