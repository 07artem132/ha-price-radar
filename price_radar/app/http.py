"""Спільний HTTP-клієнт і незалежні від провайдерів транспорт та паузи."""

import asyncio
import json
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

import aiohttp
from yarl import URL

from .clock import Clock

USER_AGENT = "PriceRadar (+https://github.com/07artem132/ha-price-radar)"
PAUSE_HOURS = (1, 2, 4, 6)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    body: bytes
    headers: Mapping[str, str]

    def json(self):
        return json.loads(self.body)


class Transport(Protocol):
    async def request(
        self, method: str, url: str, *, headers: Mapping[str, str], data=None,
    ) -> HttpResponse: ...


class AiohttpTransport:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def request(self, method, url, *, headers, data=None) -> HttpResponse:
        async with self._session.request(method, url, headers=headers, data=data, allow_redirects=False) as response:
            return HttpResponse(response.status, await response.read(), response.headers)


class ReplayTransport:
    def __init__(self, responses: Mapping[tuple[str, str], HttpResponse | Awaitable[HttpResponse] | Exception]) -> None:
        self._responses = responses
        self.requests: list[tuple[str, str]] = []
        self.request_headers: list[Mapping[str, str]] = []

    async def request(self, method, url, *, headers, data=None) -> HttpResponse:
        key = method, url
        self.requests.append(key)
        self.request_headers.append(headers)
        response = self._responses[key]
        if isinstance(response, Exception):
            raise response
        return response if isinstance(response, HttpResponse) else await response


@dataclass(frozen=True, slots=True)
class HostPause:
    until: datetime
    step: int


class PauseStore(Protocol):
    async def get(self, host: str) -> HostPause | None: ...

    async def set(self, host: str, pause: HostPause) -> None: ...

    async def clear(self, host: str) -> None: ...


class MemoryPauseStore:
    def __init__(self) -> None:
        self._pauses: dict[str, HostPause] = {}

    async def get(self, host: str) -> HostPause | None:
        return self._pauses.get(host)

    async def set(self, host: str, pause: HostPause) -> None:
        self._pauses[host] = pause

    async def clear(self, host: str) -> None:
        self._pauses.pop(host, None)


class HostPaused(Exception):
    def __init__(self, until: datetime) -> None:
        super().__init__(until.isoformat())
        self.until = until


@dataclass(slots=True)
class _Host:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_start: datetime | None = None


def _is_pausing_response(response: HttpResponse) -> bool:
    if response.status in (403, 429):
        return True
    return response.status == 503 and (
        any(key.lower() == "cf-mitigated" and value.lower() == "challenge"
            for key, value in response.headers.items())
        or b"<title>just a moment" in response.body[:4096].lower()
    )


class HttpClient:
    def __init__(self, transport: Transport, clock: Clock, pauses: PauseStore) -> None:
        self._transport = transport
        self._clock = clock
        self._pauses = pauses
        self._hosts: dict[str, _Host] = {}

    async def request(self, method: str, url: str, *, params=None, headers=None, data=None) -> HttpResponse:
        target = URL(url).extend_query(params) if params is not None else URL(url)
        host = target.host
        if host is None:
            raise ValueError("HTTP-запит потребує хоста")
        if host not in self._hosts:
            self._hosts[host] = _Host()
        state = self._hosts[host]
        method, url = method.upper(), str(target)
        headers = {"User-Agent": USER_AGENT, **(headers or {})}
        async with state.lock:
            pause = await self._pauses.get(host)
            if pause is not None and pause.until > self._clock.now():
                raise HostPaused(pause.until)
            for attempt in range(3):
                if state.last_start is not None:
                    delay = 1 - (self._clock.now() - state.last_start).total_seconds()
                    if delay > 0:
                        await self._clock.sleep(delay)
                state.last_start = self._clock.now()
                try:
                    response = await self._transport.request(method, url, headers=headers, data=data)
                except TimeoutError:
                    if attempt == 2:
                        raise
                    continue
                if _is_pausing_response(response):
                    step = min(pause.step + 1, len(PAUSE_HOURS) - 1) if pause is not None else 0
                    until = self._clock.now() + timedelta(hours=PAUSE_HOURS[step])
                    await self._pauses.set(host, HostPause(until, step))
                    raise HostPaused(until)
                if pause is not None and 200 <= response.status < 300:
                    await self._pauses.clear(host)
                if response.status < 500 or attempt == 2:
                    return response
