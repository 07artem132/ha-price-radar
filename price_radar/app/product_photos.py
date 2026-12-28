"""Короткочасний доступ до фото товарів у вибраному магазині або підтвердженій онлайн-пропозиції."""

import hmac
import json
import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Awaitable, Callable
from datetime import timedelta
from hashlib import sha256
from secrets import token_bytes

from .clock import Clock
from .db import Database
from .discovery import Discovery
from .media import ImageCache, is_online_photo, is_provider_cdn
from .settings import PRODUCTS_ENABLED

_GRANT_AGE = timedelta(minutes=15)
_GRANT = re.compile(r"[A-Za-z0-9_-]{1,3400}\.[0-9a-f]{64}")


class ProductPhotos:
    def __init__(self, database: Database, discovery: Discovery, clock: Clock, image_cache: ImageCache,
                 *, online_image: Callable[[str], Awaitable[str | None]] | None = None) -> None:
        self._db = database
        self._discovery = discovery
        self._clock = clock
        self._images = image_cache
        self._online_image = online_image
        self._secret = token_bytes(32)

    def _sign(self, scope: str) -> str:
        return hmac.digest(self._secret, scope.encode("ascii"), "sha256").hex()

    def _grant(self, row: dict, scope: tuple) -> None:
        encoded = urlsafe_b64encode(json.dumps(scope, separators=(",", ":")).encode()).decode().rstrip("=")
        if len(encoded) <= 3400:
            row["photo_token"] = f"{encoded}.{self._sign(encoded)}"

    def _decorate_row(self, row: dict, expires: int, *, card_hash: str | None) -> None:
        self._grant(row, (row["chain"], row["store_id"], row["product_key"], expires, card_hash))

    def decorate_online(self, rows: list[dict]) -> None:
        expires = int((self._clock.now() + _GRANT_AGE).timestamp())
        for row in rows:
            image = row.pop("image", None)
            if self._online_image and row["state"] == "fresh" and is_online_photo(row["source"], image):
                # None замість фізичної мережі: інша область дії, точне оголошення та версія фото.
                self._grant(row, (None, row["source"], row["product_key"], expires, sha256(image.encode()).hexdigest()))

    def decorate_catalog(self, items: list[dict]) -> None:
        expires = int((self._clock.now() + _GRANT_AGE).timestamp())
        for item in items:
            for row in item["offers"]:
                card = row["card"]
                if row["source"] != "archive" and is_provider_cdn(card.get("image")):
                    self._decorate_row(row, expires, card_hash=card["content_hash"])

    async def decorate(self, payload: dict, *, from_search: bool) -> None:
        if not (rows := payload.get("offers")):
            return
        # Пошуковий рядок може не містити фото, хоча SKU вже має локальне джерело.
        saved = await self._db.product_panel_photo_keys([row["product_key"] for row in rows]) if from_search else None
        expires = int((self._clock.now() + _GRANT_AGE).timestamp())
        for row in rows:
            has_photo = row.pop("_has_photo", False)
            if not (has_photo if saved is None else row["product_key"] in saved):
                continue
            self._decorate_row(row, expires, card_hash=row.get("card_version"))

    async def _current(self, chain: str, store_id: str, expires: int) -> bool:
        if expires <= self._clock.now().timestamp():
            return False
        settings, policy = await self._db.settings_state()
        if not self._discovery.policy.resolve(PRODUCTS_ENABLED.key, policy["values"], settings)["value"]:
            return False
        stores = await self._discovery.selected_stores(refresh=False, chains=(chain,))
        return any(store.chain == chain and store.store_id == store_id for store in stores)

    async def _read_online(self, provider: str, key: str, expires: int, version: str, fetch: bool) -> bytes | None:
        if not self._online_image or expires <= self._clock.now().timestamp():
            return None
        source = await self._online_image(key)
        if source is None or sha256(source.encode()).hexdigest() != version:
            return None
        body = await self._images.product_photo(source, fetch=fetch, online=provider)
        if body is None or expires <= self._clock.now().timestamp() or await self._online_image(key) != source:
            return None
        return body

    async def read(self, token: str, *, fetch: bool) -> bytes | None:
        if not _GRANT.fullmatch(token):
            return None
        encoded, _, signature = token.partition(".")
        if not hmac.compare_digest(signature, self._sign(encoded)):
            return None
        # Підпис звіряється до декодування. У гранті немає фрази пошуку чи адреси CDN.
        chain, store_id, product_key, expires, card_hash = json.loads(urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        if chain is None:
            return await self._read_online(store_id, product_key, expires, card_hash, fetch)
        if not await self._current(chain, store_id, expires):
            return None
        source = await self._db.product_panel_image(chain, product_key, card_hash)
        if source is None:
            return None
        body = await self._images.product_photo(source, fetch=fetch)
        # Налаштування або строк дії можуть змінитися, поки читається диск чи мережа.
        return body if body is not None and await self._current(chain, store_id, expires) else None
