"""Ліниве завантаження й дисковий кеш фотографій товарів."""

import asyncio
import os
import re
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import Lock

import aiohttp
from PIL import Image, ImageOps
from yarl import URL

from .clock import Clock
from .http import HostBlocked, HostPaused, HttpClient

CACHE_BYTES = 100 * 1024**2
PHOTO_AGE = timedelta(days=30).total_seconds()
CDN_HOSTS = {
    "images.silpo.ua", "src.zakaz.atbmarket.com", "images.avrora.ua", "varus.ua",
    "pwa-api.eva.ua", "cdn-prod.eva.ua",
}


def _is_provider_cdn(source: str) -> bool:
    try:
        url = URL(source)
        return (url.scheme == "https" and url.port == 443 and url.user is None and url.password is None
                and (url.host in CDN_HOSTS or re.fullmatch(r"img[0-9]+\.zakaz\.ua", url.host or "") is not None))
    except ValueError:
        return False


def _jpeg(body: bytes) -> bytes | None:
    try:
        with Image.open(BytesIO(body)) as image:
            image.thumbnail((600, 600), Image.Resampling.LANCZOS)
            ImageOps.exif_transpose(image, in_place=True)
            output = BytesIO()
            (image if image.mode == "RGB" else image.convert("RGB")).save(output, "JPEG", quality=85)
            return output.getvalue()
    except (Image.DecompressionBombError, OSError, ValueError):
        return None


class ImageCache:
    def __init__(self, directory: Path, http: HttpClient, clock: Clock) -> None:
        self._directory = directory
        self._http = http
        self._clock = clock
        self._disk_lock = Lock()
        self._downloads = tuple(asyncio.Lock() for _ in range(16))

    async def get(self, source: str) -> bytes | None:
        if not _is_provider_cdn(source):
            return None
        digest = sha256(source.encode()).hexdigest()
        path = self._directory / f"{digest}.jpg"
        async with self._downloads[int(digest[0], 16)]:
            cached = await asyncio.to_thread(self._read, path)
            if cached is not None:
                return cached
            try:
                response = await self._http.request("GET", source)
            except (HostBlocked, HostPaused, aiohttp.ClientError, TimeoutError):
                return None
            if response.status != 200:
                return None
            encoded = await asyncio.to_thread(_jpeg, response.body)
            if encoded is not None:
                await asyncio.to_thread(self._write, path, encoded)
            return encoded

    def _read(self, path: Path) -> bytes | None:
        with self._disk_lock:
            try:
                stat = path.stat()
            except FileNotFoundError:
                return None
            now = self._clock.now().timestamp()
            if now - stat.st_mtime >= PHOTO_AGE:
                return None
            body = path.read_bytes()
            # mtime — час завантаження, atime — останній доступ для LRU.
            os.utime(path, ns=(int(now * 10**9), stat.st_mtime_ns))
            return body

    def _write(self, path: Path, body: bytes) -> None:
        with self._disk_lock:
            self._directory.mkdir(parents=True, exist_ok=True)
            total = len(body)
            entries = []
            with os.scandir(self._directory) as files:
                for item in files:
                    if item.name == path.name or not item.name.endswith(".jpg") or not item.is_file():
                        continue
                    stat = item.stat()
                    total += stat.st_size
                    entries.append((stat.st_atime_ns, item.path, stat.st_size))
            if total > CACHE_BYTES:
                for _, name, size in sorted(entries):
                    os.unlink(name)
                    total -= size
                    if total <= CACHE_BYTES:
                        break
            pending = self._directory / ".photo.tmp"
            pending.write_bytes(body)
            now = self._clock.now().timestamp()
            os.utime(pending, (now, now))
            pending.replace(path)
