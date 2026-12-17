"""Локальне читання збереженого плану без нового підбору й кошика."""

from datetime import datetime
from uuid import UUID

from .db import Database
from .quantity_offers import visible_quantity_explanations
from .settings import CONDITIONAL_EXPLANATIONS, PolicyRegistry


def apply_plan_visibility(payload: dict, registry: PolicyRegistry, state: tuple[dict, dict], now: datetime) -> None:
    settings, policy = state
    enabled = registry.resolve(CONDITIONAL_EXPLANATIONS.key, policy["values"], settings)["value"]
    visible_quantity_explanations(payload, enabled, now)


async def read_plan(database: Database, registry: PolicyRegistry, raw_id: str, now: datetime) -> dict | None:
    try:
        plan_id = UUID(raw_id)
    except ValueError:
        return None
    payload = await database.saved_plan(plan_id, now)
    if payload is not None:
        apply_plan_visibility(payload, registry, await database.settings_state(), now)
    return payload
