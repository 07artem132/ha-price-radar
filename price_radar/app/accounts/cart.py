"""HTTP-операції з кошиком акаунта, без оформлення й оплати."""

from asyncio import Lock
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from math import isfinite
from uuid import UUID

from aiohttp import ClientError, web

from ..clock import Clock
from ..db import Database
from ..http import HostBlocked, HostPaused
from .adapters import AccountFailure, CartAdapter, CartMode, CartRejected, SessionExpired
from .store import AccountStore

_PlanValidator = Callable[[dict, str, CartMode | None], Awaitable[None]]
_NETWORK_ERRORS = (ClientError, OSError, TimeoutError)
_PREPARE_ERRORS = (CartRejected, AccountFailure, HostBlocked, HostPaused, *_NETWORK_ERRORS)
_UNCERTAIN_MESSAGE = "Результат запису невідомий. Перегляньте кошик перед новою дією."


@dataclass
class _Cart:
    adapter: CartAdapter
    lock: Lock = field(default_factory=Lock)
    pending: tuple[UUID, str] | None = None
    uncertain: dict[UUID, datetime] = field(default_factory=dict)


class CartApi:
    def __init__(
        self, database: Database, accounts: AccountStore, clock: Clock, *,
        recipe_validator: _PlanValidator | None = None,
    ) -> None:
        self._database = database
        self._accounts = accounts
        self._clock = clock
        self._recipe_validator = recipe_validator
        self._adapters: dict[str, _Cart] = {}

    def register_adapter(self, chain: str, adapter: CartAdapter) -> None:
        self._adapters[chain] = _Cart(adapter)

    async def add_plan_states(self, payload: dict) -> None:
        if not payload["stores"]:
            return
        states = {row["chain"]: row["state"] for row in await self._accounts.list() if row["chain"] in self._adapters}
        for group in payload["stores"]:
            store = group["store"]
            store["account"] = states.get(store["chain"], "unsupported")

    async def view(self, request: web.Request) -> web.Response:
        async def view(cart: _Cart, _session: str) -> dict:
            return await cart.adapter.cart_view()

        return await self._run(request.match_info["chain"], view)

    async def prepare(self, request: web.Request) -> web.Response:
        chain = request.match_info["chain"]

        async def prepare(cart: _Cart, session: str) -> dict:
            return await self._prepare(cart, session, chain, await self._payload(request), recipe_only=False)

        return await self._run(chain, prepare)

    async def prepare_plan(self, chain: str, payload: dict, *, recipe_only: bool = False) -> web.Response:
        async def prepare(cart: _Cart, session: str) -> dict:
            return await self._prepare(cart, session, chain, payload, recipe_only=recipe_only)

        return await self._run(chain, prepare)

    async def bonuses(self, request: web.Request) -> web.Response:
        async def bonuses(cart: _Cart, _session: str) -> dict:
            return await self._bonuses(cart, request)

        return await self._run(request.match_info["chain"], bonuses)

    async def _session(self, chain: str, cart: _Cart) -> str:
        account = next(row for row in await self._accounts.list() if row["chain"] == chain)
        state, session = account["state"], account["connected_at"]
        if cart.pending is not None and (state != "connected" or cart.pending[1] != session):
            cart.pending = None
        if state != "connected":
            raise CartRejected(409, "account_not_connected", state=state)
        return session

    async def _run(self, chain: str, operation: Callable[[_Cart, str], Awaitable[dict]]) -> web.Response:
        if (cart := self._adapters.get(chain)) is None:
            return web.json_response({"error": "unsupported"}, status=501)
        async with cart.lock:
            try:
                result = await operation(cart, await self._session(chain, cart))
            except CartRejected as exc:
                return web.json_response(exc.payload, status=exc.status)
            except SessionExpired:
                cart.pending = None
                return web.json_response({"error": "account_not_connected", "state": "expired"}, status=409)
            except AccountFailure as exc:
                return web.json_response({"error": exc.reason}, status=502)
            except (HostBlocked, HostPaused):
                return web.json_response({"error": "blocked"}, status=503)
            except _NETWORK_ERRORS:
                return web.json_response({"error": "network"}, status=502)
        return web.json_response(result)

    @staticmethod
    async def _payload(request: web.Request) -> dict:
        try:
            payload = await request.json()
        except ValueError:
            raise CartRejected(400, "invalid_json") from None
        if not isinstance(payload, dict):
            raise CartRejected(400, "invalid_payload")
        return payload

    async def _prepare(self, cart: _Cart, session: str, chain: str, payload: dict, *, recipe_only: bool) -> dict:
        if not isinstance(payload, dict):
            raise CartRejected(400, "invalid_payload")
        mode = payload.get("mode")
        raw_id = payload.get("plan_id")
        if payload.keys() - {"mode", "plan_id"} or mode not in (None, "merge", "replace") or not isinstance(raw_id, str):
            raise CartRejected(400, "invalid_prepare")
        try:
            plan_id = UUID(raw_id)
        except ValueError:
            raise CartRejected(400, "invalid_prepare") from None
        now = self._clock.now()
        plan = await self._database.saved_plan(plan_id, now, include_recipe_inputs=True)
        confirmation = plan_id, session
        if plan is None:
            was_pending = cart.pending == confirmation
            if was_pending:
                cart.pending = None
            if recipe_only or was_pending:
                raise _stale_plan()
            raise CartRejected(404, "plan_not_found")

        is_recipe = "recipe" in plan or "_recipe_inputs" in plan
        if recipe_only and not is_recipe:
            raise CartRejected(404, "plan_not_found")
        groups = [group for group in plan["stores"] if group["store"]["chain"] == chain and group["items"]]
        if not groups:
            raise CartRejected(400, "no_chain_items")
        if len(groups) > 1:
            if is_recipe:
                raise CartRejected(400, "multiple_pickup_stores", message="Створіть окремий план для одного магазину.")
            raise CartRejected(400, "multiple_pickup_stores")
        group = groups[0]
        store, items = group["store"]["store_id"], group["items"]

        if not is_recipe:
            async def before_write() -> None:
                cart.pending = None

            return await cart.adapter.cart_prepare(store, items, mode, before_write=before_write)

        if mode is None and "mode" in payload:
            raise CartRejected(400, "invalid_prepare")
        result = await self._prepare_recipe(cart, chain, confirmation, plan, group, mode)
        result["excluded_chains"] = list(dict.fromkeys(
            row["store"]["chain"] for row in plan["stores"] if row["items"] and row["store"]["chain"] != chain
        ))
        return result

    async def _prepare_recipe(
        self, cart: _Cart, chain: str, confirmation: tuple[UUID, str], plan: dict, group: dict,
        mode: CartMode | None,
    ) -> dict:
        plan_id, session = confirmation
        now = self._clock.now()
        for expired in [key for key, deadline in cart.uncertain.items() if deadline <= now]:
            del cart.uncertain[expired]
        if plan_id in cart.uncertain:
            raise CartRejected(409, "prepare_uncertain", message=_UNCERTAIN_MESSAGE)
        if mode is not None and cart.pending != confirmation:
            raise CartRejected(409, "cart_confirmation_required", message="Спочатку перегляньте вміст кошика.")

        try:
            validator = self._recipe_validator
            if validator is None or not {"recipe", "_recipe_inputs"} <= plan.keys():
                raise _stale_plan()
            deadline = datetime.fromisoformat(plan["recipe"]["valid_until"])
            if deadline <= now:
                raise _stale_plan()
            await validator(plan, chain, mode)
        except _PREPARE_ERRORS:
            if cart.pending == confirmation:
                cart.pending = None
            raise

        writing = False

        async def before_recipe_write() -> None:
            nonlocal writing
            try:
                if deadline <= self._clock.now():
                    raise _stale_plan()
                await validator(plan, chain, mode)
                if await self._session(chain, cart) != session:
                    raise CartRejected(409, "account_changed", message="Акаунт змінився. Перегляньте план повторно.")
                if deadline <= self._clock.now():
                    raise _stale_plan()
            except _PREPARE_ERRORS:
                if cart.pending == confirmation:
                    cart.pending = None
                raise
            cart.pending = None
            writing = True

        completed = False
        try:
            result = await cart.adapter.cart_prepare(
                group["store"]["store_id"], group["items"], mode,
                before_write=before_recipe_write, retry_session=False,
            )
            completed = True
        except _PREPARE_ERRORS as exc:
            if writing:
                raise CartRejected(502, "prepare_uncertain", message=_UNCERTAIN_MESSAGE) from None
            if isinstance(exc, CartRejected) and exc.status == 409 and exc.payload["error"] == "cart_not_empty":
                cart.pending = confirmation
            raise
        finally:
            if writing and not completed:
                # Скасування після відправлення також не дозволяє сліпий повтор.
                cart.uncertain[plan_id] = deadline
        cart.pending = None
        return result

    async def _bonuses(self, cart: _Cart, request: web.Request) -> dict:
        payload = await self._payload(request)
        amount = payload.get("amount")
        if (payload.keys() != {"amount"} or type(amount) not in (int, float) or amount < 0
                or isinstance(amount, float) and not isfinite(amount)):
            raise CartRejected(400, "invalid_amount")
        result = await cart.adapter.cart_apply_bonuses(Decimal(str(amount)))
        cart.pending = None
        return result


def _stale_plan() -> CartRejected:
    return CartRejected(409, "plan_stale", message="План застарів. Створіть і підтвердьте новий план.")
