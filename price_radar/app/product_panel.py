"""Локальна сторінка відомих пропозицій, без запуску збору."""

import json
import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import UTC, datetime
from hashlib import sha256

from .clock import Clock
from .db import Database
from .discovery import Discovery
from .payloads import json_fields
from .settings import PRODUCTS_ENABLED, InvalidSettings

_PAGE_SIZE = 24
_CURSOR = re.compile(r"[A-Za-z0-9_-]{1,1024}")


def _decode_cursor(cursor: str, selection: str) -> tuple[datetime, str, str, str]:
    try:
        if not _CURSOR.fullmatch(cursor):
            raise ValueError
        fields = json.loads(urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(fields, list):
            raise ValueError
        context, seen_at, chain, store_id, product_key = fields
        if not all(isinstance(item, str) and item and item.isprintable()
                   for item in (context, seen_at, chain, store_id, product_key)):
            raise ValueError
        timestamp = datetime.fromisoformat(seen_at)
        if timestamp.utcoffset() != UTC.utcoffset(None):
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        raise InvalidSettings("invalid_cursor") from None
    if context != selection:
        raise InvalidSettings("selection_changed", status=409)
    return timestamp, chain, store_id, product_key


def _encode_cursor(selection: str, row) -> str:
    fields = selection, row["seen_at"].isoformat(), row["chain"], row["store_id"], row["product_key"]
    return urlsafe_b64encode(json.dumps(fields, separators=(",", ":"), ensure_ascii=False).encode()).decode().rstrip("=")


async def known_products(database: Database, discovery: Discovery, clock: Clock, cursor: str | None) -> dict:
    settings, policy = await database.settings_state()
    if not discovery.policy.resolve(PRODUCTS_ENABLED.key, policy["values"], settings)["value"]:
        return {"enabled": False}

    selected = await discovery.selected_stores(refresh=False)
    locations = [(store.chain, store.store_id, discovery.registry[store.chain].price_scope) for store in selected]
    # Продовження залежить від точного набору магазинів, а не від їхніх назв чи помилок.
    selection = sha256(json.dumps(locations, separators=(",", ":")).encode()).hexdigest()
    after = _decode_cursor(cursor, selection) if cursor is not None else None
    now = clock.now().astimezone(UTC)
    rows = await database.known_product_offers(locations, now, after, _PAGE_SIZE + 1) if locations else []
    next_cursor = _encode_cursor(selection, rows[_PAGE_SIZE - 1]) if len(rows) > _PAGE_SIZE else None
    if next_cursor is not None:
        rows.pop()
    known = bool(rows) or (bool(locations) and after is not None
                           and bool(await database.known_product_offers(locations, now, None, 1)))

    diagnostics = discovery.errors
    stores = []
    names = {}
    for store in selected:
        row = {"chain": store.chain, "store_id": store.store_id, "name": store.name}
        if error := diagnostics.get(store.chain):
            row["error"] = error["kind"]
        stores.append(row)
        names[store.chain, store.store_id] = store.name
    return {
        "enabled": True,
        "offers": [json_fields({**row, "store_name": names[row["chain"], row["store_id"]]}) for row in rows],
        "stores": stores,
        "coverage": "known" if known else "no_offers" if stores else "no_stores",
        "next_cursor": next_cursor,
        "observed_at": now.isoformat(),
    }
