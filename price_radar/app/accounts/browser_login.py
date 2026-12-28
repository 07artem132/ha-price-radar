"""Одна інтерактивна сесія входу ABKit, окрема від браузера сканування."""

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

from ..browser import REQUEST_TIMEOUT, AbHost, BrowserCallError, BrowserEngine
from ..clock import Clock
from . import CHAINS
from .flows import LoginFlow, LoginPage, LoginResult
from .store import AccountStore

IDLE_TIMEOUT = timedelta(minutes=10)
FRAME_INTERVAL = 0.25
LoginStatus = Literal["connected", "idle", "closed"]


class LoginBusy(Exception):
    """Сесія входу або вихід уже триває."""


class _Page:
    def __init__(self, host: AbHost, block: int) -> None:
        self._host = host
        self._block = block
        self.url = ""

    async def call(self, op: str, **fields: Any) -> Any:
        async with asyncio.timeout(REQUEST_TIMEOUT):
            return await self._host.call(op, block=self._block, **fields)

    async def evaluate(self, js: str) -> Any:
        return (await self.call("eval", function=js, world="page")).get("value")

    async def cookies(self) -> list[dict]:
        return (await self.call("cookies"))["cookies"]

    async def navigation(self) -> AsyncIterator[LoginPage]:
        after = 0
        while True:
            batch = await self._host.call("events", block=self._block, after=after, wait=True)
            after = batch["next"]
            changed = next((event for event in reversed(batch["events"])
                            if event["type"] in {"loaded", "url"}), None)
            if changed is not None:
                state = await self.call("state")
                if not state["loading"] and state["url"] == changed["url"]:
                    self.url = state["url"]
                    yield self


class _LoginSession:
    def __init__(self, engine: BrowserEngine, profile: Path, flow: LoginFlow, clock: Clock) -> None:
        self._engine = engine
        self._profile = profile
        self._flow = flow
        self._clock = clock
        self._deadline = clock.now() + IDLE_TIMEOUT
        self._page: _Page | None = None
        self._host: AbHost | None = None

    async def run(self, frames: Callable[[bytes], Awaitable[None]],
                  inputs: AsyncIterator[list[dict]]) -> LoginResult | LoginStatus:
        receive = asyncio.create_task(self._receive(inputs))
        idle = asyncio.create_task(self._idle())
        browse = asyncio.create_task(self._browse(frames))
        tasks = (receive, idle, browse)
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                if task.done():
                    return task.result()
        finally:
            for task in tasks:
                task.cancel()
            # Після закриття WebSocket aiohttp може скасувати обробник уже під час прибирання.
            # Не віддаємо профіль наступній сесії, поки поточний ABKit ще працює.
            cleanup = asyncio.create_task(self._close(tasks))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise

    async def _close(self, tasks: tuple[asyncio.Task, ...]) -> None:
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._host is not None:
            await self._host.close()

    async def _idle(self) -> LoginStatus:
        while (remaining := (self._deadline - self._clock.now()).total_seconds()) > 0:
            await self._clock.sleep(remaining)
        return "idle"

    async def _receive(self, inputs: AsyncIterator[list[dict]]) -> LoginStatus:
        async for events in inputs:
            self._deadline = self._clock.now() + IDLE_TIMEOUT
            if (page := self._page) is not None:
                try:
                    await page.call("input", events=events, live=True)
                except BrowserCallError as exc:
                    if exc.kind not in {"input", "invalid"}:
                        raise
        return "closed"

    async def _browse(self, frames: Callable[[bytes], Awaitable[None]]) -> LoginResult:
        url = await self._flow.begin()
        executable = await self._engine.host()
        self._profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._profile.chmod(0o700)
        self._host = host = await AbHost.start(executable, self._profile)
        async with asyncio.timeout(REQUEST_TIMEOUT):
            opened = await host.call("open", url=url)
        self._page = page = _Page(host, opened["block"])
        capture = asyncio.create_task(self._capture(page, frames))
        check = asyncio.create_task(self._check(page))
        try:
            await asyncio.wait((capture, check), return_when=asyncio.FIRST_COMPLETED)
            if capture.done():
                capture.result()  # Виняток передавання кадру завершує сесію.
            return check.result()
        finally:
            self._page = None
            capture.cancel()
            check.cancel()
            await asyncio.gather(capture, check, return_exceptions=True)

    async def _check(self, page: _Page) -> LoginResult:
        async for navigated in page.navigation():
            if (result := await self._flow.check(navigated)) is not None:
                return result

    async def _capture(self, page: _Page, send: Callable[[bytes], Awaitable[None]]) -> None:
        previous = None
        while True:
            frame = (await page.call("capture", format="jpeg", quality=70, failUnresponsive=True))["data"]
            if frame != previous:
                await send(base64.b64decode(frame))
                previous = frame
            await asyncio.sleep(FRAME_INTERVAL)


class LoginManager:
    def __init__(self, engine: BrowserEngine, store: AccountStore, clock: Clock, data_dir: Path) -> None:
        self._engine = engine
        self._store = store
        self._clock = clock
        self._accounts_dir = data_dir / "accounts"
        self._flows: dict[str, Callable[[], LoginFlow]] = {}
        self._active: str | None = None
        self._logout: set[str] = set()

    def register_flow(self, chain: str, flow_factory: Callable[[], LoginFlow]) -> None:
        if chain not in CHAINS:
            raise ValueError("Невідома мережа")
        self._flows[chain] = flow_factory

    def supports(self, chain: str) -> bool:
        return chain in self._flows

    @asynccontextmanager
    async def session(self, chain: str) -> AsyncIterator[_LoginSession]:
        if self._active is not None or chain in self._logout:
            raise LoginBusy
        self._active = chain
        try:
            yield _LoginSession(self._engine, self._accounts_dir / chain / "profile", self._flows[chain](), self._clock)
        finally:
            self._active = None

    async def complete(self, chain: str, result: LoginResult) -> None:
        await self._store.connect(chain, result.secret, result.label, result.expires_at)

    async def logout(self, chain: str) -> dict:
        if self._active == chain or chain in self._logout:
            raise LoginBusy
        self._logout.add(chain)
        try:
            return await self._store.logout(chain)
        finally:
            self._logout.remove(chain)
