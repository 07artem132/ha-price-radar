"""HTTP-операції з кошиком акаунта, без оформлення й оплати."""

from asyncio import Lock
from collections.abc import Awaitable, Callable
from decimal import Decimal
from math import isfinite
from uuid import UUID

from aiohttp import ClientError, web

from ..clock import Clock
from ..db import Database
from ..http import HostBlocked, HostPaused
from .adapters import AccountFailure, CartAdapter, CartRejected, SessionExpired
from .store import AccountStore


class CartApi:
    def __init__(self, database: Database, accounts: AccountStore, clock: Clock) -> None:
        self._database = database
        self._accounts = accounts
        self._clock = clock
        self._adapters: dict[str, tuple[CartAdapter, Lock]] = {}

    def register_adapter(self, chain: str, adapter: CartAdapter) -> None:
        self._adapters[chain] = adapter, Lock()

    async def add_plan_states(self, payload: dict) -> None:
        if not payload["stores"]:
            return
        states = {row["chain"]: row["state"] for row in await self._accounts.list() if row["chain"] in self._adapters}
        for group in payload["stores"]:
            store = group["store"]
            store["account"] = states.get(store["chain"], "unsupported")

    async def view(self, request: web.Request) -> web.Response:
        return await self._run(request, self._view)

    async def prepare(self, request: web.Request) -> web.Response:
        return await self._run(request, self._prepare)

    async def bonuses(self, request: web.Request) -> web.Response:
        return await self._run(request, self._bonuses)

    async def _run(self, request: web.Request,
                   operation: Callable[[CartAdapter, web.Request], Awaitable[dict]]) -> web.Response:
        chain = request.match_info["chain"]
        if (entry := self._adapters.get(chain)) is None:
            return web.json_response({"error": "unsupported"}, status=501)
        adapter, lock = entry
        async with lock:
            state = next(row["state"] for row in await self._accounts.list() if row["chain"] == chain)
            if state != "connected":
                return web.json_response({"error": "account_not_connected", "state": state}, status=409)
            try:
                result = await operation(adapter, request)
            except CartRejected as exc:
                return web.json_response(exc.payload, status=exc.status)
            except SessionExpired:
                return web.json_response({"error": "account_not_connected", "state": "expired"}, status=409)
            except AccountFailure as exc:
                return web.json_response({"error": exc.reason}, status=502)
            except (HostBlocked, HostPaused):
                return web.json_response({"error": "blocked"}, status=503)
            except (ClientError, OSError, TimeoutError):
                return web.json_response({"error": "network"}, status=502)
        return web.json_response(result)

    @staticmethod
    async def _view(adapter: CartAdapter, _request: web.Request) -> dict:
        return await adapter.cart_view()

    @staticmethod
    async def _payload(request: web.Request) -> dict:
        try:
            payload = await request.json()
        except ValueError:
            raise CartRejected(400, "invalid_json") from None
        if not isinstance(payload, dict):
            raise CartRejected(400, "invalid_payload")
        return payload

    async def _prepare(self, adapter: CartAdapter, request: web.Request) -> dict:
        payload = await self._payload(request)
        mode = payload.get("mode")
        raw_id = payload.get("plan_id")
        if payload.keys() - {"mode", "plan_id"} or mode not in (None, "merge", "replace") or not isinstance(raw_id, str):
            raise CartRejected(400, "invalid_prepare")
        try:
            plan_id = UUID(raw_id)
        except ValueError:
            raise CartRejected(400, "invalid_prepare") from None
        plan = await self._database.saved_plan(plan_id, self._clock.now())
        if plan is None:
            raise CartRejected(404, "plan_not_found")
        chain = request.match_info["chain"]
        groups = [group for group in plan["stores"] if group["store"]["chain"] == chain and group["items"]]
        if not groups:
            raise CartRejected(400, "no_chain_items")
        if len(groups) > 1:
            raise CartRejected(400, "multiple_pickup_stores")
        group = groups[0]
        return await adapter.cart_prepare(group["store"]["store_id"], group["items"], mode)

    async def _bonuses(self, adapter: CartAdapter, request: web.Request) -> dict:
        payload = await self._payload(request)
        amount = payload.get("amount")
        if (payload.keys() != {"amount"} or type(amount) not in (int, float) or amount < 0
                or isinstance(amount, float) and not isfinite(amount)):
            raise CartRejected(400, "invalid_amount")
        return await adapter.cart_apply_bonuses(Decimal(str(amount)))
