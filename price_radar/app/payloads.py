"""Єдине представлення пропозицій для HTTP API і знімків."""

from dataclasses import fields
from datetime import date
from decimal import Decimal

from .analysis import Evaluation
from .providers.base import Offer


def json_value(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def json_fields(payload: dict) -> dict:
    return {key: json_value(value) for key, value in payload.items()}


def offer_payload(offer: Offer) -> dict:
    payload = {field.name: json_value(getattr(offer, field.name)) for field in fields(offer)
               if field.name != "promotion_ends_at" or offer.promotion_ends_at is not None}
    payload.update(product_key=offer.product_key, last_seen=payload["seen_at"])
    return payload


def evaluation_payload(evaluation: Evaluation) -> dict:
    return {field.name: json_value(getattr(evaluation, field.name)) for field in fields(evaluation)}
