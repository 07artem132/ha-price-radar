"""Спільний HTTP-клієнт і незалежні від провайдерів транспорт та паузи."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

import aiohttp
from yarl import URL

from .clock import Clock

USER_AGENT = "PriceRadar (+https://github.com/07artem132/ha-price-radar)"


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
        async with self._session.request(method, url, headers=headers, data=data) as response:
            return HttpResponse(response.status, await response.read(), response.headers)


class ReplayTransport:
    def __init__(self, responses: Mapping[tuple[str, str], HttpResponse]) -> None:
        self._responses = responses
        self.requests: list[tuple[str, str]] = []

    async def request(self, method, url, *, headers, data=None) -> HttpResponse:
        key = method, url
        self.requests.append(key)
        return self._responses[key]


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


class HttpClient:
    def __init__(self, transport: Transport, clock: Clock, pauses: PauseStore) -> None:
        self._transport = transport
        self._clock = clock
        self._pauses = pauses

    async def request(self, method: str, url: str, *, params=None, headers=None, data=None) -> HttpResponse:
        target = URL(url).extend_query(params) if params is not None else URL(url)
        pause = await self._pauses.get(target.host)
        if pause is not None and pause.until > self._clock.now():
            raise HostPaused(pause.until)
        return await self._transport.request(
            method.upper(), str(target), headers={"User-Agent": USER_AGENT, **(headers or {})}, data=data,
        )
