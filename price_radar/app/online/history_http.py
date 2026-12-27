"""Спільна локальна історія онлайн-пропозиції для HA та панелі."""

from contextlib import nullcontext
from decimal import Decimal
import re

from aiohttp import web

from ..analysis import history_read_days
from ..payloads import evaluation_payload, json_fields
from ..product_history import parse_history_days, stream_history
from ..settings import InvalidSettings
from .service import OnlineService

_QUANTITY = re.compile(r"[0-9]{1,10}(?:\.[0-9]{1,6})?")


def _error(reason: str, status: int = 400) -> web.Response:
    return web.json_response({"error": reason}, status=status, headers={"Cache-Control": "no-store"})


async def online_history(request: web.Request, *, service: OnlineService) -> web.StreamResponse:
    query = request.query
    raw = query.get("quantity", "1")
    if (set(query) - {"product_key", "quantity", "unit", "days"} or len(query) != len(set(query))
            or not _QUANTITY.fullmatch(raw)):
        return _error("invalid_online_history_query")
    try:
        days = parse_history_days(query.get("days", "all"))
    except ValueError:
        return _error("invalid_days")
    try:
        async with service.history(query.get("product_key", ""), history_read_days(days),
                                   quantity=Decimal(raw), unit=query.get("unit", "piece")) as result:
            if result is None:
                return _error("product_not_found", 404)
            metadata = json_fields({
                "product_key": result.product_key, "title": result.title, "url": result.url, "image": result.image,
                "price_scope": "chain", "scope_id": "*", "reference": [], "as_of": result.as_of,
                "quantity": result.quantity, "unit": result.unit, "state": result.state, "reason": result.reason,
                "current_price": result.current_price, "includes_delivery": False,
                "evaluation": evaluation_payload(result.evaluation) if result.evaluation is not None else None,
            })
            return await stream_history(request, nullcontext(result.points), result.as_of, days, lambda _: metadata)
    except InvalidSettings as exc:
        return _error(str(exc), exc.status)
