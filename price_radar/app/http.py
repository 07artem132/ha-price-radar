"""Спільний HTTP-клієнт і незалежні від провайдерів транспорт та паузи."""

import asyncio
import errno
import json
import logging
import socket
from collections.abc import Awaitable, Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from ipaddress import IPv6Address, ip_address
from typing import Protocol

import aiohttp
from aiohttp.resolver import ThreadedResolver
from yarl import URL

from .clock import Clock
from .recipe_urls import RecipeURL

USER_AGENT = "PriceRadar (+https://github.com/07artem132/ha-price-radar)"
PAUSE_HOURS = (1, 2, 4, 6)
BROWSER_TTL = timedelta(hours=24)
_LOGGER = logging.getLogger(__name__)

_attempt_budget: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar("http_attempt_budget", default=None)


@contextmanager
def http_attempt_budget(charge: Callable[[], Awaitable[None]]):
    token = _attempt_budget.set(charge)
    try:
        yield
    finally:
        _attempt_budget.reset(token)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    body: bytes
    headers: Mapping[str, str]
    cookies: Mapping = field(default_factory=dict)

    def json(self):
        return json.loads(self.body)


ResponseReader = Callable[[aiohttp.ClientResponse], Awaitable[bytes]]


class Transport(Protocol):
    async def request(
        self, method: str, url: str, *, headers: Mapping[str, str], data=None, read_body: ResponseReader | None = None,
    ) -> HttpResponse: ...


class RecipeConnectionError(ValueError):
    """Безпечна для показу причина відмови мережі без зовнішньої адреси."""


def _public_ip(host: str) -> bool:
    address = ip_address(host)
    if not address.is_global or address.is_multicast or address.is_reserved:
        return False
    return not isinstance(address, IPv6Address) or (
        address.scope_id is None and address.ipv4_mapped is None
        and address.sixtofour is None and address.teredo is None and not address.is_site_local
    )


class _PublicResolver(ThreadedResolver):
    async def resolve(self, host, port=0, family=socket.AF_UNSPEC):
        results = await super().resolve(host, port, family)
        # Це адреси, за якими aiohttp відкриє сокет, а не окремий попередній DNS-запит.
        if not results or any(not _public_ip(result["host"]) for result in results):
            raise OSError(errno.EACCES, "DNS повернув непублічну адресу")
        return results


def public_https_session() -> aiohttp.ClientSession:
    # Без проксі, DNS-кешу та повторного використання сокета: кожне підключення
    # проходить ту саму перевірку; TLS звіряє ім’я з URL, а не числову адресу.
    connector = aiohttp.TCPConnector(resolver=_PublicResolver(), use_dns_cache=False, force_close=True, ssl=True)
    return aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=10),
                                 cookie_jar=aiohttp.DummyCookieJar(), trust_env=False)


class AiohttpTransport:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def request(self, method, url, *, headers, data=None, read_body=None) -> HttpResponse:
        async with self._session.request(method, url, headers=headers, data=data, allow_redirects=False) as response:
            body = await response.read() if read_body is None else await read_body(response)
            return HttpResponse(response.status, body, response.headers, response.cookies)


class ReplayTransport:
    def __init__(self, responses: Mapping[tuple[str, str], HttpResponse | Awaitable[HttpResponse] | Exception]) -> None:
        self._responses = responses
        self.requests: list[tuple[str, str]] = []
        self.request_headers: list[Mapping[str, str]] = []

    async def request(self, method, url, *, headers, data=None, read_body=None) -> HttpResponse:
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

    async def browser_until(self, host: str) -> datetime | None: ...

    async def set_browser(self, host: str, until: datetime) -> None: ...


class MemoryPauseStore:
    def __init__(self) -> None:
        self._pauses: dict[str, HostPause] = {}
        self._browser: dict[str, datetime] = {}

    async def get(self, host: str) -> HostPause | None:
        return self._pauses.get(host)

    async def set(self, host: str, pause: HostPause) -> None:
        self._pauses[host] = pause

    async def clear(self, host: str) -> None:
        self._pauses.pop(host, None)

    async def browser_until(self, host: str) -> datetime | None:
        return self._browser.get(host)

    async def set_browser(self, host: str, until: datetime) -> None:
        self._browser[host] = until


class HostPaused(Exception):
    def __init__(self, until: datetime, *, status: int | None = None) -> None:
        super().__init__(until.isoformat())
        self.until = until
        self.status = status


class HostBlocked(Exception):
    """Браузерна перевірка не пройдена або рушій недоступний; капчі не розв'язуються."""

    def __init__(self, until: datetime | None, reason: str) -> None:
        super().__init__(reason)
        self.until = until
        self.reason = reason


class ChallengeNotPassed(Exception):
    """Сторінка перевірки не пропустила до даних за відведений час."""


class BrowserUnavailable(Exception):
    """Браузерний рушій не вдалося підготувати; причина — для `/health`."""


@dataclass(slots=True)
class _Host:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_start: datetime | None = None


def is_challenge(response: HttpResponse) -> bool:
    """Сторінка браузерної перевірки WAF (Cloudflare), а не звичайна відмова."""
    return response.status in (403, 503) and (
        any(key.lower() == "cf-mitigated" and value.lower() == "challenge"
            for key, value in response.headers.items())
        or b"<title>just a moment" in response.body[:4096].lower()
    )


def _is_pausing_response(response: HttpResponse) -> bool:
    return response.status in (403, 418, 429) or is_challenge(response)


class HttpClient:
    def __init__(
        self, transport: Transport, clock: Clock, pauses: PauseStore, *, browser: Transport | None = None,
        recipe_transport: Transport | None = None,
    ) -> None:
        self._transport = transport
        self._browser = browser
        self._recipe_transport = recipe_transport
        self._clock = clock
        self._pauses = pauses
        self._hosts: dict[str, _Host] = {}

    async def _pause(self, host: str, previous: HostPause | None) -> datetime:
        step = min(previous.step + 1, len(PAUSE_HOURS) - 1) if previous is not None else 0
        until = self._clock.now() + timedelta(hours=PAUSE_HOURS[step])
        await self._pauses.set(host, HostPause(until, step))
        return until

    async def request(
        self, method: str, url: str, *, params=None, headers=None, data=None,
        cookies: aiohttp.CookieJar | None = None, browser_fallback: bool = True, read_body: ResponseReader | None = None,
    ) -> HttpResponse:
        target = URL(url).extend_query(params) if params is not None else URL(url)
        return await self._request(method, target, self._transport, headers=headers, data=data, cookies=cookies,
                                   browser_fallback=browser_fallback, read_body=read_body)

    async def request_recipe(
        self, method: str, target: RecipeURL, *, data=None, read_body: ResponseReader | None = None,
    ) -> HttpResponse:
        if self._recipe_transport is None:
            raise RecipeConnectionError("Безпечний транспорт рецептів недоступний")
        try:
            return await self._request(method, target.url, self._recipe_transport, data=data, read_body=read_body)
        except aiohttp.ClientConnectorCertificateError:
            raise RecipeConnectionError("Не вдалося перевірити сертифікат HTTPS") from None
        except aiohttp.ClientSSLError:
            raise RecipeConnectionError("Не вдалося встановити захищене з’єднання HTTPS") from None
        except aiohttp.ClientConnectorDNSError:
            raise RecipeConnectionError("Не вдалося підтвердити публічну адресу сайту") from None
        except aiohttp.ClientError:
            raise RecipeConnectionError("Не вдалося з’єднатися із сайтом рецептів") from None

    async def _request(
        self, method: str, target: URL, plain_transport: Transport, *, headers=None, data=None,
        cookies: aiohttp.CookieJar | None = None, browser_fallback: bool = False,
        read_body: ResponseReader | None = None,
    ) -> HttpResponse:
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
            browser = False
            may_use_browser = browser_fallback and self._browser is not None
            if may_use_browser:
                browser_until = await self._pauses.browser_until(host)
                browser = browser_until is not None and browser_until > self._clock.now()
            attempt = 0
            while True:
                if state.last_start is not None:
                    delay = 1 - (self._clock.now() - state.last_start).total_seconds()
                    if delay > 0:
                        await self._clock.sleep(delay)
                if (charge := _attempt_budget.get()) is not None:
                    await charge()
                state.last_start = self._clock.now()
                transport = self._browser if browser else plain_transport
                request_headers = headers
                if cookies is not None and not browser and (filtered := cookies.filter_cookies(target)):
                    request_headers = {**headers, "Cookie": filtered.output(header="", sep=";").strip()}
                try:
                    if read_body is None or browser:
                        response = await transport.request(method, url, headers=request_headers, data=data)
                    else:
                        response = await transport.request(method, url, headers=request_headers, data=data, read_body=read_body)
                except TimeoutError:
                    _LOGGER.debug("HTTP %s: час очікування вичерпано", method)
                    attempt += 1
                    if attempt == 3:
                        raise
                    continue
                except ChallengeNotPassed as exc:
                    raise HostBlocked(await self._pause(host, pause), "challenge_not_passed") from exc
                except BrowserUnavailable as exc:
                    raise HostBlocked(None, str(exc)) from exc
                _LOGGER.debug("HTTP %s: статус %d", method, response.status)
                if not browser and may_use_browser and is_challenge(response):
                    # Хост 24 год ходить через браузерний рушій, далі знову пробується звичайний HTTP.
                    await self._pauses.set_browser(host, self._clock.now() + BROWSER_TTL)
                    browser = True
                    continue
                if cookies is not None and not browser:
                    received = response.cookies or SimpleCookie(response.headers.get("Set-Cookie", ""))
                    cookies.update_cookies(received, target)
                if _is_pausing_response(response):
                    raise HostPaused(await self._pause(host, pause), status=response.status)
                if pause is not None and 200 <= response.status < 300:
                    await self._pauses.clear(host)
                attempt += 1
                if response.status < 500 or attempt == 3:
                    return response
