"""Потокові JSON-відповіді з історією цін."""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from datetime import date

from aiohttp import web

from .analysis import SUMMARY_HISTORY_DAYS, PricePoint, history_read_days, history_summary, history_window_start
from .clock import KYIV, Clock
from .db import Database
from .discovery import Discovery
from .package_history import public_package
from .payloads import json_fields
from .providers.base import Store


def parse_history_days(value: str, *, minimum: int = 1) -> int | None:
    if value == "all":
        return None
    days = int(value)
    if not minimum <= days <= date.max.toordinal():
        raise ValueError("invalid_days")
    return days


async def stream_history(
    request: web.Request, history: AbstractAsyncContextManager[AsyncIterator[PricePoint]], today: date,
    days: int | None, metadata: Callable[[PricePoint | None], dict], *,
    include_package: bool = False, nested_summary: bool = False,
) -> web.StreamResponse:
    if request.method == "HEAD":
        return web.Response(content_type="application/json")
    response = web.StreamResponse(headers={"Content-Type": "application/json"})
    recent = []
    recent_start = history_window_start(today, SUMMARY_HISTORY_DAYS)
    start = history_window_start(today, days)
    chunk = bytearray()
    comma = b""
    async with history as points:
        point = await anext(points, None)
        prefix = json.dumps(metadata(point), ensure_ascii=False).encode()
        await response.prepare(request)
        chunk.extend(prefix[:-1] + b', "points": [')
        while point is not None:
            if point["day"] >= recent_start:
                recent.append(point)
            if point["day"] >= start:
                payload = json_fields(point)
                if include_package:
                    payload["package"] = public_package(point["package"], point["price"])
                chunk.extend(comma)
                chunk.extend(json.dumps(payload, ensure_ascii=False).encode())
                comma = b", "
                if len(chunk) >= 16_384:
                    await response.write(chunk)
                    chunk = bytearray()
            point = await anext(points, None)
    summary = json_fields(history_summary(recent, today))
    if nested_summary:
        summary = {"summary": summary}
    chunk.extend(b'], ' + json.dumps(summary).encode()[1:])
    await response.write_eof(chunk)
    return response


async def panel_product_history(
    request: web.Request, database: Database, discovery: Discovery, clock: Clock, source: Store,
    product_key: str, days: int | None,
) -> web.StreamResponse:
    now = clock.now()
    today = now.astimezone(KYIV).date()
    price_scope = discovery.registry[source.chain].price_scope
    scope_id = source.store_id if price_scope == "store" else "*"
    retained_days = await database.history_retention_days((product_key, scope_id), now, today)

    def metadata(first: PricePoint | None) -> dict:
        if days is None:
            from_day = first["day"] if first is not None else today
        else:
            from_day = history_window_start(today, min(days, retained_days or days))
        return {
            "days": "all" if days is None else days,
            "retained_days": retained_days,
            "from_day": from_day.isoformat(),
            "to_day": today.isoformat(),
            "price_scope": price_scope,
            "store_name": source.name,
        }

    history = database.iter_history(product_key, scope_id, today, history_read_days(days), public_as_of=now)
    return await stream_history(request, history, today, days, metadata, nested_summary=True)
