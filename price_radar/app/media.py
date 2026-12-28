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
from .http import HostBlocked, HostPaused, HttpClient, ResponseStream

CACHE_BYTES = 100 * 1024**2
PHOTO_AGE = timedelta(days=30).total_seconds()
_PRODUCT_BYTES = 5 * 1024**2
_PRODUCT_PIXELS = 16 * 1024**2
_PRODUCT_FORMATS = ("JPEG", "PNG", "WEBP", "GIF")
# Деякі вузли Zakaz віддають JPEG з нестандартним MIME image/jpg.
_PRODUCT_TYPES = frozenset(("image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif", "application/octet-stream"))
_VARUS_IMAGE_PATH = re.compile(r"/img/product/294/294/[1-9][0-9]*")
_OFF_PHOTO = re.compile(
    r"https://images\.openfoodfacts\.org/images/products/[0-9]{3}/[0-9]{3}/[0-9]{3}/[0-9]{4}"
    r"/front_[a-z]{2,3}\.[0-9]{1,12}\.(?:200|400)\.jpg",
)
CDN_HOSTS = {
    "images.silpo.ua", "src.zakaz.atbmarket.com", "images.avrora.ua",
    "pwa-api.eva.ua", "cdn-prod.eva.ua",
}


# Приймаємо лише адреси файлів із публічних карток конкретного джерела.
# Архів, скан стежень та кеш збагачення не дістають нових джерел.
_ONLINE_PHOTOS = {
    "epicentr_online": re.compile(r"https://cdn\.27\.ua/[0-9]+/(?:[0-9a-f]{2}/){2}[A-Za-z0-9_-]+\.(?:jpe?g|webp|png)"),
    "maudau": re.compile(r"https://image\.maudau\.com\.ua/(?:webp/)?size/(?:md|origin)/products/"
                         r"(?:[0-9a-f]{2}/){3}[0-9a-f-]{32,36}(?:\.(?:jpe?g|webp|png))?"),
    "prom": re.compile(r"https://images\.prom\.ua/[0-9]+_w[0-9]+_h[0-9]+_[a-z0-9_-]+\.(?:jpe?g|webp|png)"),
    "rozetka": re.compile(r"https://content[12]?\.rozetka\.com\.ua/goods/images/base_action/[1-9][0-9]*\.jpg"),
}


def is_online_photo(provider: str, source: object) -> bool:
    pattern = _ONLINE_PHOTOS.get(provider)
    return isinstance(source, str) and pattern is not None and pattern.fullmatch(source) is not None


def is_provider_cdn(source: object) -> bool:
    if not isinstance(source, str) or not source:
        return False
    try:
        url = URL(source)
        if url.scheme != "https" or url.port != 443 or url.user is not None or url.password is not None:
            return False
        host = url.host
        if host == "varus.ua":
            # Цей хост обслуговує і звичайний сайт та API магазину.
            return (_VARUS_IMAGE_PATH.fullmatch(url.raw_path) is not None
                    and (not url.raw_query_string or re.fullmatch(r"t=[1-9][0-9]*", url.raw_query_string) is not None))
        return host in CDN_HOSTS or re.fullmatch(r"img[0-9]+\.zakaz\.ua", host or "") is not None
    except ValueError:
        return False


async def _read_product_image(response: ResponseStream) -> bytes:
    # Транспорт не розпаковує відповідь; CDN повинен виконати Accept-Encoding: identity.
    if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
        return b""
    if response.status == 503:
        return await response.content.read(4096)  # Ознака браузерної перевірки для спільної паузи.
    if response.status != 200 or response.content_type not in _PRODUCT_TYPES:
        return b""
    with BytesIO() as output:
        remaining = _PRODUCT_BYTES + 1
        while remaining and (chunk := await response.content.read(min(remaining, 64 * 1024))):
            output.write(chunk)
            remaining -= len(chunk)
        return output.getvalue() if remaining else b""


def _jpeg(body: bytes, *, product: bool = False) -> bytes | None:
    try:
        with Image.open(BytesIO(body), formats=_PRODUCT_FORMATS if product else None) as image:
            if product and image.width * image.height > _PRODUCT_PIXELS:
                return None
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
        return await self._get(source, fetch=True, product=False)

    async def product_photo(self, source: str, *, fetch: bool, enrichment: bool = False,
                            online: str | None = None) -> bytes | None:
        try:
            return await self._get(source, fetch=fetch, product=True, enrichment=enrichment, online=online)
        except OSError:
            return None

    async def has_product_photo(self, source: str, *, enrichment: bool = False) -> bool:
        location = self._location(source, enrichment)
        if location is None:
            return False
        return await asyncio.to_thread(self._valid, location[1])

    def _location(self, source: str, enrichment: bool, online: str | None = None) -> tuple[int, Path] | None:
        if online is not None:
            if not is_online_photo(online, source):
                return None
        elif not (_OFF_PHOTO.fullmatch(source) if enrichment else is_provider_cdn(source)):
            return None
        digest = sha256(source.encode()).hexdigest()
        return int(digest[0], 16), self._directory / f"{digest}.jpg"

    def _valid(self, path: Path) -> bool:
        try:
            return self._clock.now().timestamp() - path.stat().st_mtime < PHOTO_AGE
        except OSError:
            return False

    async def _get(self, source: str, *, fetch: bool, product: bool, enrichment: bool = False,
                   online: str | None = None) -> bytes | None:
        location = self._location(source, enrichment, online)
        if location is None:
            return None
        shard, path = location
        if not fetch:
            return await asyncio.to_thread(self._read, path)
        async with self._downloads[shard]:
            cached = await asyncio.to_thread(self._read, path)
            if cached is not None:
                return cached
            try:
                if product:
                    response = await self._http.request_public_image(source, read_body=_read_product_image)
                else:
                    response = await self._http.request("GET", source)
            except (HostBlocked, HostPaused, aiohttp.ClientError, TimeoutError):
                return None
            if response.status != 200 or not response.body:
                return None
            encoded = await asyncio.to_thread(_jpeg, response.body, product=product)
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
