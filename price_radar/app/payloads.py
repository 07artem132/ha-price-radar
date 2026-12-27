"""Єдине представлення пропозицій для HTTP API і знімків."""

from dataclasses import fields
from datetime import date, datetime
from decimal import Decimal

from .analysis import Evaluation
from .personal_offers import PersonalOffer, PersonalOffers
from .providers.base import Offer


def json_value(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def json_fields(payload: dict) -> dict:
    return {key: json_value(value) for key, value in payload.items()}


def personal_payload(offer: PersonalOffer) -> dict:
    return {"kind": offer.kind, "price": json_value(offer.price), "auto_applied": offer.auto_applied,
            "conditions": offer.conditions, "valid_until": json_value(offer.valid_until)}


def offer_payload(offer: Offer) -> dict:
    payload = {field.name: json_value(getattr(offer, field.name)) for field in fields(offer)
               if field.name not in {"personal", "card_price", "promotion_ends_at", "explicit_package",
                                     "explicit_pack_count", "regular_price", "public_quantity", "review"}}
    if offer.promotion_ends_at is not None:
        payload["promotion_ends_at"] = json_value(offer.promotion_ends_at)
    if offer.card_price is not None:
        payload["card_price"] = json_value(offer.card_price)
    payload.update(product_key=offer.product_key, last_seen=payload["seen_at"])
    return payload


def personalize_payload(payload: dict, personal: PersonalOffers) -> tuple[PersonalOffer, ...]:
    card_price = payload.pop("card_price", None)
    rows = personal.for_offer(payload["product_key"], payload["store_id"], datetime.fromisoformat(payload["seen_at"]),
                              Decimal(str(card_price)) if card_price is not None else None)
    payload["personal"] = [personal_payload(offer) for offer in rows]
    return rows


def evaluation_payload(evaluation: Evaluation, *, include_evidence: bool = True) -> dict:
    result = {field.name: json_value(getattr(evaluation, field.name)) for field in fields(evaluation)
              if field.name not in {"promotion_evidence", "reference"}}
    if include_evidence and evaluation.promotion_evidence is not None:
        result["promotion_evidence"] = json_value(evaluation.promotion_evidence)
    if evaluation.reference is not None:
        result["reference"] = json_fields(evaluation.reference)
    return result
