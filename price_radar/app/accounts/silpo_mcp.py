"""Дозволені інструменти Сільпо через MCP Streamable HTTP."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Collection, Iterator, Mapping
from functools import partial

from aiohttp import ClientError

from ..http import HostBlocked, HostPaused, HttpClient, HttpResponse
from .adapters import AccountFailure, SessionExpired
from .silpo_oauth import CHAIN, SilpoOAuth
from .store import AccountStore

PROFILE = "silpo_get_my_profile"
LOYALTY = "silpo_get_loyalty_info"
OFFLINE_ORDERS = "silpo_get_my_offline_orders"
ONLINE_ORDERS = "silpo_get_my_online_orders"
PROMOS = "silpo_get_my_promos"
COUPONS = "silpo_get_my_coupons"
SEARCH = "silpo_find_products_batch"
_ADD_OR_UPDATE = "silpo_add_or_update_cart_products"
_ADD = "silpo_add_cart_products"
_UPDATE = "silpo_update_cart_products"
CART_VIEW = "silpo_get_my_shopping_cart"
CART_CREATE = "silpo_create_shopping_cart"
CART_SLOTS = "silpo_get_time_slots"
CART_REMOVE = "silpo_remove_cart_products"
CART_BONUSES = "silpo_apply_cart_bonuses"
ALLOWED_TOOLS = frozenset({PROFILE, LOYALTY, OFFLINE_ORDERS, ONLINE_ORDERS, PROMOS, COUPONS, SEARCH,
                           _ADD_OR_UPDATE, _ADD, _UPDATE, "silpo_get_stores", CART_SLOTS, CART_VIEW,
                           CART_CREATE, CART_REMOVE, CART_BONUSES})
_PROTOCOL = "2025-03-26"
_INVALID_TOKEN = re.compile(r'\berror\s*=\s*"?invalid_token\b', re.IGNORECASE)


class ToolsChanged(AccountFailure):
    def __init__(self) -> None:
        super().__init__("tools_changed")


class _SessionEnded(Exception):
    pass


def _header(headers: Mapping[str, str], name: str) -> str:
    return next((value for key, value in headers.items() if key.lower() == name), "")


def _sse_data(body: bytes) -> Iterator[str]:
    data = []
    for line in body.decode("utf-8-sig").splitlines():
        if not line and data:
            yield "\n".join(data)
            data.clear()
        elif line == "data" or line.startswith("data:"):
            data.append(line.partition(":")[2].removeprefix(" "))


async def _read_rpc_body(response, *, request_id: int) -> bytes:
    if not 200 <= response.status < 300 or response.content_type != "text/event-stream":
        return await response.read()
    # Сервер може не закрити SSE-потік після відповіді на наш запит.
    event = bytearray()
    async for line in response.content:
        event.extend(line)
        if len(event) > 4 * 1024 * 1024:
            raise AccountFailure("format_changed")
        if line not in (b"\n", b"\r\n"):
            continue
        try:
            for data in _sse_data(event):
                message = json.loads(data)
                if isinstance(message, dict) and message.get("id") == request_id:
                    return bytes(event)
        except (ValueError, UnicodeError):
            raise AccountFailure("format_changed") from None
        event.clear()
    return b""


def _result(response: HttpResponse, request_id: int) -> dict:
    try:
        media_type = _header(response.headers, "content-type").partition(";")[0].strip().lower()
        messages = map(json.loads, _sse_data(response.body)) if media_type == "text/event-stream" else (response.json(),)
        for msg in messages:
            if not isinstance(msg, dict) or msg.get("id") != request_id:
                continue
            if msg.get("jsonrpc") == "2.0" and isinstance(result := msg.get("result"), dict):
                return result
            break
    except (ValueError, UnicodeError):
        pass
    raise AccountFailure("format_changed")


class SilpoMcp:
    def __init__(self, http: HttpClient, oauth: SilpoOAuth, store: AccountStore, *, login_token: str | None = None) -> None:
        self._http, self._oauth, self._store = http, oauth, store
        self._login_token = login_token
        self._session: str | None = None
        self._session_token: str | None = None
        self._protocol = _PROTOCOL
        self._tools: dict[str, dict] | None = None
        self._last_id = 0
        self._lock = asyncio.Lock()

    async def _send(self, method: str, token: str, params: dict | None = None, *, notification: bool = False,
                    single_attempt: bool = False, before_send: Callable[[], Awaitable[None]] | None = None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if not notification:
            self._last_id += 1
            message["id"] = self._last_id
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                   "MCP-Protocol-Version": self._protocol, "Authorization": f"Bearer {token}"}
        if self._session is not None:
            headers["MCP-Session-Id"] = self._session
        data = json.dumps(message)
        read_body = None if notification else partial(_read_rpc_body, request_id=message["id"])

        async def send():
            try:
                return await self._http.request("POST", self._oauth.resource, headers=headers, data=data,
                                                browser_fallback=False, read_body=read_body, single_attempt=single_attempt,
                                                before_send=before_send)
            except (HostBlocked, HostPaused):
                raise AccountFailure("blocked") from None
            except (ClientError, OSError):
                raise AccountFailure("network") from None

        response = await send()
        if not single_attempt and response.status == 401 and _INVALID_TOKEN.search(_header(response.headers, "www-authenticate")):
            if self._login_token is not None:
                raise AccountFailure("network")
            token = await self._oauth.refresh_on_401(token)
            headers["Authorization"] = f"Bearer {token}"
            response = await send()
            if response.status == 401 and _INVALID_TOKEN.search(_header(response.headers, "www-authenticate")):
                await self._store.set_session_state(CHAIN, "expired")
                raise SessionExpired
            self._session_token = token
        if response.status == 404 and self._session is not None:
            raise _SessionEnded
        if not 200 <= response.status < 300:
            raise AccountFailure("network")
        return (None if notification else _result(response, message["id"])), response

    def _reset(self) -> None:
        self._session = self._session_token = None
        self._protocol = _PROTOCOL
        self._tools = None

    async def _initialize(self, token: str) -> None:
        self._reset()
        self._session_token = token
        result, response = await self._send("initialize", token, {
            "protocolVersion": _PROTOCOL, "capabilities": {}, "clientInfo": {"name": "Ціновий радар", "version": "1"},
        })
        protocol = result.get("protocolVersion")
        if protocol not in (_PROTOCOL, "2025-06-18", "2025-11-25"):
            raise AccountFailure("format_changed")
        self._protocol = protocol
        self._session = _header(response.headers, "mcp-session-id") or None
        await self._send("notifications/initialized", self._session_token, notification=True)

    async def _load_tools(self) -> None:
        tools, seen = {}, set()
        cursor = None
        while True:
            result, _ = await self._send("tools/list", self._session_token, {"cursor": cursor} if cursor else {})
            entries = result.get("tools")
            if not isinstance(entries, list):
                raise AccountFailure("format_changed")
            for tool in entries:
                if (isinstance(tool, dict) and isinstance(name := tool.get("name"), str)
                        and name in ALLOWED_TOOLS and isinstance(schema := tool.get("inputSchema"), dict)):
                    tools[name] = schema
            cursor = result.get("nextCursor")
            if cursor is None:
                self._tools = tools
                return
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise AccountFailure("format_changed")
            seen.add(cursor)

    async def _execute(self, operation, *, retry_session: bool = True):
        async with self._lock:
            for attempt in range(2):
                token = self._login_token or await self._oauth.access_token()
                try:
                    if self._session_token != token:
                        await self._initialize(token)
                    return await operation()
                except _SessionEnded:
                    self._reset()
                    if attempt or not retry_session:
                        raise AccountFailure("network") from None
                except BaseException:
                    # Не лишаємо напівініціалізовану сесію після помилки handshake.
                    if self._tools is None:
                        self._reset()
                    raise

    async def refresh_tools(self) -> None:
        await self._execute(self._load_tools)

    async def _tools_changed(self) -> None:
        if self._login_token is None:
            await self._store.set_session_state(CHAIN, "error", "tools_changed")
        raise ToolsChanged

    async def cart_product_tools(self) -> tuple[str, ...]:
        async def inspect():
            if self._tools is None:
                await self._load_tools()
            if _ADD_OR_UPDATE in self._tools:
                return (_ADD_OR_UPDATE,)
            if _ADD in self._tools and _UPDATE in self._tools:
                return (_ADD, _UPDATE)
            await self._tools_changed()
        return await self._execute(inspect)

    def _accepts(self, name: str, fields: Collection[str], required: frozenset[str]) -> bool:
        schema = self._tools.get(name, {})
        properties, declared = schema.get("properties", {}), schema.get("required", [])
        return (schema.get("type") == "object" and isinstance(properties, dict) and isinstance(declared, list)
                and required <= properties.keys() and all(field in fields for field in required)
                and all(isinstance(field, str) and field in fields and field in properties for field in declared))

    async def check_cart_tools(self, tools: dict[str, frozenset[str]]) -> None:
        async def check():
            if self._tools is None:
                await self._load_tools()
            if not all(self._accepts(name, fields, fields) for name, fields in tools.items()):
                await self._tools_changed()
        await self._execute(check)

    async def supports_cart_bonuses(self, fields: frozenset[str]) -> bool:
        async def check():
            if self._tools is None:
                await self._load_tools()
            return self._accepts(CART_BONUSES, fields, fields)
        return await self._execute(check)

    async def call_tool(self, name: str, arguments: dict, *, required: frozenset[str] = frozenset(),
                        retry_session: bool = True, before_call: Callable[[], Awaitable[None]] | None = None) -> object:
        if name not in ALLOWED_TOOLS:
            raise ValueError("Інструмент MCP не дозволено")

        async def call():
            if self._tools is None:
                await self._load_tools()
            if not self._accepts(name, arguments.keys(), required):
                await self._tools_changed()
            result, _ = await self._send("tools/call", self._session_token, {"name": name, "arguments": arguments},
                                         single_attempt=not retry_session, before_send=before_call)
            if result.get("isError"):
                raise AccountFailure("format_changed")
            if "structuredContent" in result:
                return result["structuredContent"]
            content = result.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text" and isinstance(text := block.get("text"), str):
                        try:
                            return json.loads(text)
                        except ValueError:
                            continue
            raise AccountFailure("format_changed")

        return await self._execute(call, retry_session=retry_session)
