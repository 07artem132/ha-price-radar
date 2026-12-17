"""Короткочасний доступ до фото товарів у вибраному магазині."""

import hmac
import json
import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import timedelta
from secrets import token_bytes

from .clock import Clock
from .db import Database
from .discovery import Discovery
from .media import ImageCache
from .settings import PRODUCTS_ENABLED

_GRANT_AGE = timedelta(minutes=15)
_GRANT = re.compile(r"[A-Za-z0-9_-]{1,384}\.[0-9a-f]{64}")


class ProductPhotos:
    def __init__(self, database: Database, discovery: Discovery, clock: Clock, image_cache: ImageCache) -> None:
        self._db = database
        self._discovery = discovery
        self._clock = clock
        self._images = image_cache
        self._secret = token_bytes(32)

    def _sign(self, scope: str) -> str:
        return hmac.digest(self._secret, scope.encode("ascii"), "sha256").hex()

    def decorate(self, payload: dict) -> None:
        expires = int((self._clock.now() + _GRANT_AGE).timestamp())
        for row in payload.get("offers", ()):
            if not row.pop("_has_photo", False):
                continue
            scope = row["chain"], row["store_id"], row["product_key"], expires
            encoded = urlsafe_b64encode(json.dumps(scope, separators=(",", ":")).encode()).decode().rstrip("=")
            if len(encoded) <= 384:
                row["photo_token"] = f"{encoded}.{self._sign(encoded)}"

    async def _current(self, chain: str, store_id: str, expires: int) -> bool:
        if expires <= self._clock.now().timestamp():
            return False
        settings, policy = await self._db.settings_state()
        if not self._discovery.policy.resolve(PRODUCTS_ENABLED.key, policy["values"], settings)["value"]:
            return False
        stores = await self._discovery.selected_stores(refresh=False, chains=(chain,))
        return any(store.chain == chain and store.store_id == store_id for store in stores)

    async def read(self, token: str, *, fetch: bool) -> bytes | None:
        if not _GRANT.fullmatch(token):
            return None
        encoded, _, signature = token.partition(".")
        if not hmac.compare_digest(signature, self._sign(encoded)):
            return None
        # Підпис звіряється до декодування. У гранті немає фрази пошуку чи адреси CDN.
        chain, store_id, product_key, expires = json.loads(urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
        if not await self._current(chain, store_id, expires):
            return None
        source = await self._db.product_panel_image(chain, product_key)
        if source is None:
            return None
        body = await self._images.product_photo(source, fetch=fetch)
        # Налаштування або строк дії можуть змінитися, поки читається диск чи мережа.
        return body if body is not None and await self._current(chain, store_id, expires) else None
