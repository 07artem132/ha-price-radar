"""Спільний HTTP-клієнт і незалежні від провайдерів транспорт та паузи."""

import asyncio
import errno
import json
import logging
import socket
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http.cookies import SimpleCookie
from ipaddress import IPv6Address, ip_address
from typing import Protocol

import aiohttp
from aiohttp.resolver import ThreadedResolver
from multidict import CIMultiDict
from yarl import URL

from .clock import Clock
from .recipe_urls import RecipeURL

USER_AGENT = "PriceRadar (+https://github.com/07artem132/ha-price-radar)"
RECIPE_TIMEOUT = 10
PAUSE_HOURS = (1, 2, 4, 6)
BROWSER_TTL = timedelta(hours=24)
_LOGGER = logging.getLogger(__name__)

_attempt_budget: ContextVar[Callable[[], Awaitable[None]] | None] = ContextVar("http_attempt_budget", default=None)
_catalog_budget: ContextVar[Callable[[str], Awaitable[None]] | None] = ContextVar("catalog_attempt_budget", default=None)
_collection_admission: ContextVar[tuple[Callable[[], Awaitable[None]], bool] | None] = ContextVar(
    "http_collection_admission", default=None)


@contextmanager
def http_collection_admission(check: Callable[[], Awaitable[None]], *, allow_browser: bool):
    token = _collection_admission.set((check, allow_browser))
    try:
        yield
    finally:
        _collection_admission.reset(token)


@contextmanager
def http_attempt_budget(charge: Callable[[], Awaitable[None]]):
    token = _attempt_budget.set(charge)
    try:
        yield
    finally:
        _attempt_budget.reset(token)


@contextmanager
def catalog_attempt_budget(charge: Callable[[str], Awaitable[None]]):
    """Перед кожною каталожною спробою перевіряє та списує бюджет хоста."""
    token = _catalog_budget.set(charge)
    try:
        yield
    finally:
        _catalog_budget.reset(token)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status: int
    body: bytes
    headers: Mapping[str, str]
    cookies: Mapping = field(default_factory=dict)

    def json(self):
        return json.loads(self.body)


class ResponseContent(Protocol):
    async def read(self, n: int = -1) -> bytes: ...


class ResponseStream(Protocol):
    @property
    def status(self) -> int: ...

    @property
    def headers(self) -> Mapping[str, str]: ...

    @property
    def content(self) -> ResponseContent: ...

    @property
    def content_type(self) -> str: ...

    async def read(self) -> bytes: ...


ResponseReader = Callable[[ResponseStream], Awaitable[bytes]]


class Transport(Protocol):
    async def request(
        self, method: str, url: str, *, headers: Mapping[str, str], data=None, read_body: ResponseReader | None = None,
    ) -> HttpResponse: ...


class RecipeConnectionError(ValueError):
    """Безпечна для показу причина відмови мережі без зовнішньої адреси."""


class RecipeChallenge(Exception):
    """Читач виявив сторінку перевірки, далі тіло не потрібне."""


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
    return aiohttp.ClientSession(connector=connector, timeout=aiohttp.ClientTimeout(total=RECIPE_TIMEOUT),
                                 cookie_jar=aiohttp.DummyCookieJar(), trust_env=False, auto_decompress=False,
                                 headers={"Accept-Encoding": "gzip, deflate"})


class AiohttpTransport:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        # aiohttp 3.11 (Alpine 3.22) та 3.14 повторюють ідемпотентні
        # запити після розриву, зокрема на сокеті з пулу. Без цього
        # перемикача не можна гарантувати одну відправку на дозвіл.
        if not hasattr(session, "_retry_connection"):
            raise RuntimeError("aiohttp не дозволяє вимкнути приховані повтори HTTP")
        session._retry_connection = False
        self._session = session

    async def request(self, method, url, *, headers, data=None, read_body=None) -> HttpResponse:
        # HttpClient уже нормалізував URL: повторне кодування змінює запит графіків Мінфіну.
        async with self._session.request(method, URL(url, encoded=True), headers=headers, data=data,
                                         allow_redirects=False) as response:
            body = await response.read() if read_body is None else await read_body(response)
            return HttpResponse(response.status, body, response.headers, response.cookies)


@dataclass(frozen=True, slots=True)
class ReplayResponse:
    status: int
    headers: Mapping[str, str]
    chunks: Sequence[bytes | Awaitable[bytes]]
    cookies: Mapping = field(default_factory=dict)


class _ReplayContent:
    def __init__(self, chunks: Sequence[bytes | Awaitable[bytes]], count: Callable[[int], None]) -> None:
        self._chunks = iter(chunks)
        self._pending: memoryview | None = None
        self._count = count

    async def read(self, n: int = -1) -> bytes:
        if n < 0:
            return b"".join([part async for part in self.iter_any()])
        if n == 0:
            return b""
        while not self._pending:
            chunk = next(self._chunks, None)
            if chunk is None:
                return b""
            self._pending = memoryview(chunk if isinstance(chunk, bytes) else await chunk)
        part = self._pending[:n].tobytes()
        self._pending = self._pending[len(part):]
        self._count(len(part))
        return part

    async def iter_any(self):
        while chunk := await self.read(64 * 1024):
            yield chunk

    async def __aiter__(self):
        buffer = bytearray()
        async for chunk in self.iter_any():
            buffer.extend(chunk)
            start = 0
            while (end := buffer.find(b"\n", start)) >= 0:
                yield bytes(buffer[start:end + 1])
                start = end + 1
            del buffer[:start]
        if buffer:
            yield bytes(buffer)


class _ReplayStream:
    def __init__(self, status: int, headers: Mapping[str, str], content: _ReplayContent) -> None:
        self.status = status
        self.headers = CIMultiDict(headers)
        self.content = content
        self.content_type = self.headers.get("Content-Type", "application/octet-stream").partition(";")[0].strip().lower()

    async def read(self) -> bytes:
        return await self.content.read()


_Replay = HttpResponse | ReplayResponse


class ReplayTransport:
    def __init__(self, responses: Mapping[tuple[str, str], _Replay | Awaitable[_Replay] | Exception]) -> None:
        self._responses = responses
        self.requests: list[tuple[str, str]] = []
        self.request_headers: list[Mapping[str, str]] = []
        self.request_data: list = []
        self.response_bytes_read: list[int] = []

    async def request(self, method, url, *, headers, data=None, read_body=None) -> HttpResponse:
        key = method, url
        index = len(self.requests)
        self.requests.append(key)
        self.request_headers.append(headers)
        self.request_data.append(dict(data) if isinstance(data, Mapping) else data)
        self.response_bytes_read.append(0)
        response = self._responses[key]
        if isinstance(response, Exception):
            raise response
        if not isinstance(response, (HttpResponse, ReplayResponse)):
            response = await response
        if isinstance(response, HttpResponse) and read_body is None:
            self.response_bytes_read[index] = len(response.body)
            return response

        def count(size: int) -> None:
            self.response_bytes_read[index] += size

        chunks = response.chunks if isinstance(response, ReplayResponse) else (response.body,)
        stream = _ReplayStream(response.status, response.headers, _ReplayContent(chunks, count))
        body = await stream.read() if read_body is None else await read_body(stream)
        return HttpResponse(response.status, body, response.headers, response.cookies)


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
    interval: float = 1


def has_challenge_header(headers: Mapping[str, str]) -> bool:
    return any(key.lower() == "cf-mitigated" and value.lower() == "challenge"
               for key, value in headers.items())


def is_challenge(response: HttpResponse) -> bool:
    """Сторінка браузерної перевірки WAF (Cloudflare), а не звичайна відмова."""
    return response.status in (403, 503) and (
        has_challenge_header(response.headers)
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
        self._public_transport = recipe_transport
        self._clock = clock
        self._pauses = pauses
        self._hosts: dict[str, _Host] = {}

    async def _pause(self, host: str, previous: HostPause | None) -> datetime:
        step = min(previous.step + 1, len(PAUSE_HOURS) - 1) if previous is not None else 0
        until = self._clock.now() + timedelta(hours=PAUSE_HOURS[step])
        await self._pauses.set(host, HostPause(until, step))
        return until

    async def request(
        self, method: str, url: str | URL, *, params=None, headers=None, data=None,
        cookies: aiohttp.CookieJar | None = None, browser_fallback: bool = True, read_body: ResponseReader | None = None,
        single_attempt: bool = False, before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> HttpResponse:
        target = URL(url).extend_query(params) if params is not None else URL(url)
        return await self._request(method, target, self._transport, headers=headers, data=data, cookies=cookies,
                                   browser_fallback=browser_fallback, read_body=read_body,
                                   single_attempt=single_attempt, before_send=before_send)

    async def request_public_image(self, source: str, *, read_body: ResponseReader) -> HttpResponse:
        # CDN уже звірено з переліком провайдерів; DNS перевіряється при підключенні.
        if self._public_transport is None:
            raise aiohttp.ClientConnectionError("Безпечний HTTPS-транспорт недоступний")
        return await self._request(
            "GET", URL(source), self._public_transport,
            headers={"Accept-Encoding": "identity"}, read_body=read_body, single_attempt=True,
        )

    async def set_recipe_interval(self, host: str, interval: float) -> None:
        state = self._host(host)
        async with state.lock:
            state.interval = max(1, interval)

    def _host(self, host: str) -> _Host:
        if host not in self._hosts:
            self._hosts[host] = _Host()
        return self._hosts[host]

    async def request_recipe(
        self, method: str, target: RecipeURL, *, data=None, read_body: ResponseReader | None = None,
        interval_from_response: Callable[[HttpResponse], float] | None = None,
        before_start: Callable[[], None] | None = None,
    ) -> HttpResponse:
        if self._public_transport is None:
            raise RecipeConnectionError("Безпечний транспорт рецептів недоступний")
        try:
            return await self._request(method, target.url, self._public_transport, data=data, read_body=read_body,
                                       recipe=True, interval_from_response=interval_from_response,
                                       before_start=before_start)
        except TimeoutError:
            raise RecipeConnectionError("Сайт не відповів за 10 секунд") from None
        except aiohttp.ClientConnectorCertificateError:
            raise RecipeConnectionError("Не вдалося перевірити сертифікат HTTPS") from None
        except aiohttp.ClientSSLError:
            raise RecipeConnectionError("Не вдалося встановити захищене з’єднання HTTPS") from None
        except aiohttp.ClientConnectorDNSError:
            raise RecipeConnectionError("Не вдалося підтвердити публічну адресу сайту") from None
        except aiohttp.ClientError:
            raise RecipeConnectionError("Не вдалося з’єднатися із сайтом рецептів") from None

    async def _recipe_attempt(self, send: Awaitable[HttpResponse], started: datetime) -> HttpResponse:
        async def deadline():
            await self._clock.sleep(RECIPE_TIMEOUT - (self._clock.now() - started).total_seconds())

        timer = asyncio.create_task(deadline())
        exchange = asyncio.ensure_future(send)
        try:
            done, _ = await asyncio.wait((timer, exchange), return_when=asyncio.FIRST_COMPLETED)
            if timer in done:
                raise TimeoutError
            return exchange.result()
        finally:
            timer.cancel()
            exchange.cancel()
            await asyncio.gather(timer, exchange, return_exceptions=True)

    async def _request(
        self, method: str, target: URL, plain_transport: Transport, *, headers=None, data=None,
        cookies: aiohttp.CookieJar | None = None, browser_fallback: bool = False,
        read_body: ResponseReader | None = None, recipe: bool = False, single_attempt: bool = False,
        interval_from_response: Callable[[HttpResponse], float] | None = None,
        before_start: Callable[[], None] | None = None,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> HttpResponse:
        host = target.host
        if host is None:
            raise ValueError("HTTP-запит потребує хоста")
        state = self._host(host)
        method, url = method.upper(), str(target)
        headers = {"User-Agent": USER_AGENT, **(headers or {})}
        charge_catalog = _catalog_budget.get()
        admission = _collection_admission.get()
        async with state.lock:
            pause = await self._pauses.get(host)
            if pause is not None and pause.until > self._clock.now():
                raise HostPaused(pause.until)
            browser = False
            # ABKit може створювати власні навігації та повтори поза обліком і перевіркою обсягу.
            may_use_browser = (charge_catalog is None and browser_fallback and self._browser is not None
                               and (admission is None or admission[1]))
            if may_use_browser:
                browser_until = await self._pauses.browser_until(host)
                browser = browser_until is not None and browser_until > self._clock.now()
            attempt = 0
            while True:
                if state.last_start is not None:
                    delay = state.interval - (self._clock.now() - state.last_start).total_seconds()
                    if delay > 0:
                        await self._clock.sleep(delay)
                if (charge := _attempt_budget.get()) is not None:
                    await charge()
                if before_start is not None:
                    before_start()
                if before_send is not None:
                    await before_send()
                if charge_catalog is not None:
                    await charge_catalog(host)
                if admission is not None:
                    await admission[0]()
                state.last_start = self._clock.now()
                transport = self._browser if browser else plain_transport
                request_headers = headers
                if cookies is not None and not browser and (filtered := cookies.filter_cookies(target)):
                    request_headers = {**headers, "Cookie": filtered.output(header="", sep=";").strip()}
                try:
                    if read_body is None or browser:
                        send = transport.request(method, url, headers=request_headers, data=data)
                    else:
                        send = transport.request(method, url, headers=request_headers, data=data, read_body=read_body)
                    response = await self._recipe_attempt(send, state.last_start) if recipe else await send
                except RecipeChallenge:
                    raise HostPaused(await self._pause(host, pause)) from None
                except TimeoutError:
                    if recipe or single_attempt:
                        raise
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
                if _is_pausing_response(response) or (recipe and has_challenge_header(response.headers)):
                    raise HostPaused(await self._pause(host, pause), status=response.status)
                if interval_from_response is not None:
                    state.interval = max(1, interval_from_response(response))
                if pause is not None and 200 <= response.status < 300:
                    await self._pauses.clear(host)
                attempt += 1
                if recipe or single_attempt or response.status < 500 or attempt == 3:
                    return response
