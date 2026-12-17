"""Локальна публічна історія вибраного SKU для панелі."""

from datetime import timedelta

from .analysis import REFERENCE_DAYS, history_summary
from .clock import KYIV, Clock
from .db import Database
from .discovery import Discovery
from .payloads import json_fields
from .providers.base import Store


async def panel_product_history(
    database: Database, discovery: Discovery, clock: Clock, source: Store, product_key: str, days: int,
) -> dict:
    retained_days = await database.history_retention_days()
    now = clock.now()
    today = now.astimezone(KYIV).date()
    from_day = today - timedelta(days=min(days, retained_days) - 1)
    price_scope = discovery.registry[source.chain].price_scope
    scope_id = source.store_id if price_scope == "store" else "*"
    history = await database.history(product_key, scope_id, today, max(days, REFERENCE_DAYS),
                                     public_only=True, now=now)
    return {
        "days": days,
        "retained_days": retained_days,
        "from_day": from_day.isoformat(),
        "to_day": today.isoformat(),
        "price_scope": price_scope,
        "store_name": source.name,
        "points": [json_fields(point) for point in history if point["day"] >= from_day],
        "summary": json_fields(history_summary(history, today)),
    }
