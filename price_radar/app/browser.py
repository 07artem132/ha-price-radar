"""Браузерний транспорт ABKit для хостів зі сторінкою перевірки браузера (D22, ADR 0003)."""

import asyncio
import base64
import hashlib
import json
import logging
import platform
import shutil
import tarfile
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import aiohttp
from yarl import URL

from .http import BrowserUnavailable, ChallengeNotPassed, HttpResponse, is_challenge

LOGGER = logging.getLogger(__name__)

ABKIT_VERSION = "0.2.10"
MIN_REVISION = 2
_BUILD_URL = "https://build.stencil.so/d/abkit/20261210-053324-adbbe09"
CHALLENGE_TIMEOUT = 30.0
IDLE_TIMEOUT = 120.0
REQUEST_TIMEOUT = 20.0
# Заголовки, які в браузері ставить сам рушій, як у звичайному вікні.
_ENGINE_HEADERS = frozenset({"user-agent", "accept-encoding", "connection", "host", "content-length"})

EngineState = Literal["absent", "downloading", "ready", "failed"]


@dataclass(frozen=True, slots=True)
class EngineBuild:
    version: str
    url: str
    sha256: str


# Архітектура → збірка рушія для образу add-on'а (Alpine, musl).
ENGINE_BUILDS: dict[str, EngineBuild] = {
    "x86_64": EngineBuild(
        ABKIT_VERSION, f"{_BUILD_URL}/abkit-{ABKIT_VERSION}-linux-musl-x64.tar.gz",
        "89e5b1b9f37ab94746c2f11826f7969a88851c033ac3f65f579e136ffc02d057",
    ),
}


class BrowserCrashed(ConnectionError):
    """Процес ABHost завершився або не відповідає за протоколом."""


class BrowserEngine:
    """Закріплена версія ABKit у `/data/abkit/<version>`, що завантажується при першій потребі."""

    def __init__(
        self, root: Path, session: aiohttp.ClientSession, *,
        build: EngineBuild | None = ENGINE_BUILDS.get(platform.machine()), host: Path | None = None,
    ) -> None:
        self._root = root
        self._session = session
        self._build = build
        self._lock = asyncio.Lock()
        self.reason: str | None = None
        self._host = host
        if host is None and build is not None and self._installed_host(build).is_file():
            self._host = self._installed_host(build)
        self.state: EngineState = "ready" if self._host is not None else "absent"

    def _installed_host(self, build: EngineBuild) -> Path:
        return self._root / build.version / "abkit" / "ABHost"

    def as_dict(self) -> dict[str, str]:
        result = {"state": self.state}
        if self.reason is not None:
            result["reason"] = self.reason
        return result

    async def host(self) -> Path:
        async with self._lock:
            if self._host is not None:
                return self._host
            if self.state == "failed":
                raise BrowserUnavailable(self.reason or "failed")
            if self._build is None:
                return self._fail(f"unsupported_architecture: {platform.machine()}")
            self.state = "downloading"
            try:
                await self._install(self._build)
            except BrowserUnavailable as exc:
                return self._fail(str(exc))
            except (aiohttp.ClientError, OSError, TimeoutError) as exc:
                return self._fail(f"download_failed: {type(exc).__name__}")
            except tarfile.TarError as exc:
                return self._fail(f"extract_failed: {exc}")
            self._host = self._installed_host(self._build)
            self.state = "ready"
            return self._host

    def _fail(self, reason: str):
        LOGGER.warning("Браузерний рушій ABKit недоступний: %s", reason)
        self.state, self.reason = "failed", reason
        raise BrowserUnavailable(reason)

    async def _install(self, build: EngineBuild) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        archive = self._root / f"{build.version}.tar.gz.part"
        staging = self._root / f".{build.version}.tmp"
        digest = hashlib.sha256()
        LOGGER.info("Завантаження браузерного рушія ABKit %s", build.version)
        try:
            async with self._session.get(build.url, timeout=aiohttp.ClientTimeout(total=1800)) as response:
                if response.status != 200:
                    raise BrowserUnavailable(f"download_failed: HTTP {response.status}")
                with archive.open("wb") as file:
                    async for chunk in response.content.iter_chunked(1 << 20):
                        digest.update(chunk)
                        file.write(chunk)
            if digest.hexdigest() != build.sha256:
                raise BrowserUnavailable("sha256_mismatch")
            shutil.rmtree(staging, ignore_errors=True)
            await asyncio.to_thread(_extract, archive, staging)
            if not (staging / "abkit" / "ABHost").is_file():
                raise BrowserUnavailable("extract_failed: ABHost not found")
            staging.rename(self._root / build.version)
        finally:
            archive.unlink(missing_ok=True)
            shutil.rmtree(staging, ignore_errors=True)


def _extract(archive: Path, target: Path) -> None:
    with tarfile.open(archive) as tar:
        tar.extractall(target, filter="tar")


class AbHost:
    """Один процес ABHost: кадри «4 байти довжини LE + JSON» у stdin/stdout."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process
        self._next_id = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._reader: asyncio.Task | None = None

    @classmethod
    async def start(cls, path: Path, profile: Path) -> "AbHost":
        profile.mkdir(parents=True, exist_ok=True)
        process = await asyncio.create_subprocess_exec(
            str(path), "--data-dir", str(profile),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        host = cls(process)
        try:
            host._write({"hello": {}})
            async with asyncio.timeout(REQUEST_TIMEOUT):
                welcome = (await host._read_frame()).get("welcome") or {}
            if welcome.get("revision", 0) < MIN_REVISION:
                raise BrowserCrashed(f"ABHost revision {welcome.get('revision', 0)} < {MIN_REVISION}")
        except asyncio.CancelledError:
            await host.close()
            raise
        except (asyncio.IncompleteReadError, ConnectionError, TimeoutError, ValueError) as exc:
            await host.close()
            raise BrowserCrashed(f"ABHost не стартував: {exc}") from exc
        host._reader = asyncio.create_task(host._read_loop())
        return host

    @property
    def alive(self) -> bool:
        return self._process.returncode is None and self._reader is not None and not self._reader.done()

    @property
    def pid(self) -> int:
        return self._process.pid

    def _write(self, message: dict) -> None:
        payload = json.dumps(message).encode()
        self._process.stdin.write(len(payload).to_bytes(4, "little") + payload)

    async def _read_frame(self) -> dict:
        length = int.from_bytes(await self._process.stdout.readexactly(4), "little")
        return json.loads(await self._process.stdout.readexactly(length))

    async def _read_loop(self) -> None:
        try:
            while True:
                frame = await self._read_frame()
                future = self._pending.pop(frame.get("id"), None)
                if future is not None and not future.done():
                    future.set_result(frame.get("browser") or {})
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            pass
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(BrowserCrashed("ABHost завершився"))
            self._pending.clear()

    async def call(self, op: str, **fields):
        if not self.alive:
            raise BrowserCrashed("ABHost завершився")
        self._next_id += 1
        request_id = self._next_id
        future = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            self._write({"id": request_id, "browser": {"op": op, **fields}})
            answer = await future
        except ConnectionError as exc:
            raise BrowserCrashed(str(exc)) from exc
        finally:
            self._pending.pop(request_id, None)
        if "error" in answer:
            error = answer["error"]
            raise BrowserCallError(error.get("kind", "failed"), error.get("message", ""))
        return answer.get("ok")

    async def close(self) -> None:
        if self._process.returncode is None:
            with suppress(ConnectionError):
                self._process.stdin.close()
            try:
                async with asyncio.timeout(5):
                    await self._process.wait()
            except TimeoutError:
                self._process.kill()
                await self._process.wait()
        if self._reader is not None:
            await self._reader


@dataclass(slots=True)
class _Block:
    id: int
    after: int = 0


class BrowserCallError(BrowserCrashed):
    """Помилка операції ABHost; для провайдерів — така сама недоступність, як збій процесу."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.message = message


# Запит у світі isolated: сторінка не бачить жодного скрипту клієнта.
_FETCH = """async (url, method, headers, body, timeout) => {
  let response;
  try {
    response = await fetch(url, {method, headers, body: body ?? undefined, credentials: "include",
                                 redirect: "follow", signal: AbortSignal.timeout(timeout)});
  } catch (error) {
    return {error: error.name};
  }
  const bytes = new Uint8Array(await response.arrayBuffer());
  let binary = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  }
  return {status: response.status, headers: [...response.headers], body: btoa(binary)};
}"""


class BrowserTransport:
    """`Transport` через справжній рушій: одна вкладка на origin, профіль із cookies між сканами."""

    def __init__(
        self, engine: BrowserEngine, profile: Path, *,
        challenge_timeout: float = CHALLENGE_TIMEOUT, idle_timeout: float = IDLE_TIMEOUT,
    ) -> None:
        self.engine = engine
        self._profile = profile
        self._challenge_timeout = challenge_timeout
        self._idle_timeout = idle_timeout
        self._lock = asyncio.Lock()
        self._host: AbHost | None = None
        self._blocks: dict[str, _Block] = {}
        self._active = 0
        self._idle: asyncio.TimerHandle | None = None

    async def _ensure(self) -> AbHost:
        async with self._lock:
            if self._host is None or not self._host.alive:
                if self._host is not None:
                    await self._host.close()
                self._blocks.clear()
                self._host = await AbHost.start(await self.engine.host(), self._profile)
            return self._host

    async def request(self, method, url, *, headers, data=None, read_body=None) -> HttpResponse:
        self._active += 1
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        try:
            return await self._request(method, url, headers, data)
        finally:
            self._active -= 1
            if self._active == 0:
                self._idle = asyncio.get_running_loop().call_later(
                    self._idle_timeout, lambda: asyncio.create_task(self._close_idle()))

    async def _request(self, method, url, headers, data) -> HttpResponse:
        host = await self._ensure()
        origin = str(URL(url).origin()) + "/"
        body = data.decode() if isinstance(data, bytes) else data
        if body is not None and not isinstance(body, str):
            raise TypeError("Браузерний транспорт приймає тіло запиту лише як str або bytes")
        headers = {key: value for key, value in headers.items() if key.lower() not in _ENGINE_HEADERS}
        try:
            async with asyncio.timeout(self._challenge_timeout) as deadline:
                block = await self._block(host, origin)
                while True:
                    response = await self._fetch(host, block.id, method, url, headers, body)
                    if not is_challenge(response):
                        return response
                    # Сторінка перевірки сама ставить cookie й перезавантажується, як у вікні користувача.
                    await self._wait_loaded(host, block)
        except TimeoutError as exc:
            if deadline.expired():
                raise ChallengeNotPassed(url) from exc
            raise
        except BrowserCrashed:
            self._blocks.pop(origin, None)
            raise

    async def _block(self, host: AbHost, origin: str) -> _Block:
        if origin not in self._blocks:
            block = _Block((await host.call("open", url=origin))["block"])
            self._blocks[origin] = block
            await self._wait_loaded(host, block)
        return self._blocks[origin]

    async def _wait_loaded(self, host: AbHost, block: _Block) -> None:
        while True:
            answer = await host.call("events", block=block.id, after=block.after, wait=True)
            block.after = answer.get("next", block.after)
            if any(event.get("type") in ("loaded", "failed") for event in answer.get("events", [])):
                return

    async def _fetch(self, host, block, method, url, headers, body) -> HttpResponse:
        try:
            result = (await host.call(
                "eval", block=block, world="isolated", function=_FETCH,
                args=[url, method, headers, body, int(REQUEST_TIMEOUT * 1000)],
            ))["value"]
        except BrowserCallError as exc:
            if exc.kind == "unresponsive":
                raise TimeoutError(exc.message) from exc
            raise
        if "error" in result:
            if result["error"] in ("TimeoutError", "AbortError"):
                raise TimeoutError(url)
            raise aiohttp.ClientConnectionError(f"{result['error']}: {url}")
        return HttpResponse(result["status"], base64.b64decode(result["body"]), dict(result["headers"]))

    async def _close_idle(self) -> None:
        if self._active == 0:
            await self.aclose()

    async def aclose(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        async with self._lock:
            if self._host is not None:
                await self._host.close()
                self._host = None
            self._blocks.clear()
