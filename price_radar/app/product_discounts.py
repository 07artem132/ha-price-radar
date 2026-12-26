"""Спільна оцінка панелі виключно за публічними спостереженнями."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from .analysis import evaluate
from .clock import KYIV
from .db import Database
from .discovery import Discovery
from .media import is_provider_cdn
from .package_history import checked_gtin
from .payloads import json_fields
from .product_groups import product_group_fields
from .providers.base import Offer, PriceScope, Store
from .settings import MIN_REAL_DISCOUNT, PROMOTION_EVIDENCE

Locations = Sequence[tuple[str, str, PriceScope]]


def store_locations(discovery: Discovery, stores: Sequence[Store]) -> Locations:
    return [(store.chain, store.store_id, discovery.registry[store.chain].price_scope) for store in stores]


def store_row(discovery: Discovery, store: Store) -> dict[str, str]:
    return {"chain": store.chain, "chain_name": discovery.registry[store.chain].name,
            "store_id": store.store_id, "name": store.name}


@dataclass(frozen=True, slots=True)
class DiscountPolicy:
    thresholds: dict[str, int | float]
    evidence: bool

    @classmethod
    def read(cls, discovery: Discovery, settings: dict, values: dict, locations: Locations) -> "DiscountPolicy":
        resolve = discovery.policy.resolve
        return cls(
            {chain: resolve(MIN_REAL_DISCOUNT.key, values, settings, chain)["value"] for chain, _, _ in locations},
            resolve(PROMOTION_EVIDENCE.key, values, settings)["value"],
        )


def price_valid_until(offer: Offer) -> datetime:
    valid = offer.seen_at + timedelta(hours=24)
    return min(valid, offer.promotion_ends_at) if offer.promotion_ends_at is not None else valid


def _available(offer: Offer, now: datetime) -> bool:
    return offer.stock in ("in_stock", "running_out") and offer.seen_at <= now < price_valid_until(offer)


def normalized_category(category: str | None) -> str | None:
    return (category.strip(" ") or None) if category is not None else None


def local_offer(row) -> Offer:
    return Offer(
        row["chain"], row["store_id"], row["price_scope"], row["product_id"], row["title"], row["price"], "",
        row["stock"], row["seen_at"], ean=row["ean"], unit_price=row["unit_price"],
        unit_price_unit=row["unit_price_unit"], promotion_ends_at=row["promotion_ends_at"],
        old_price=row.get("old_price"), size_value=row.get("size_value"), size_unit=row.get("size_unit"),
        promo_from=row.get("promo_from"), promo_until=row.get("promo_until"),
        category=row.get("category"), image=row.get("image"), brand=row.get("brand"),
        weighted=row.get("weighted", False), pack_count=row.get("pack_count"), sale_kind=row["sale_kind"],
    )


def offer_row(
    offer: Offer, store_name: str, discount: dict | None, *, grouped: bool = False, review: dict | None = None,
) -> dict:
    row = json_fields({
        "chain": offer.chain, "store_id": offer.store_id, "store_name": store_name, "product_key": offer.product_key,
        "title": offer.title, "price": offer.price, "price_scope": offer.price_scope, "stock": offer.stock,
        "sale_kind": offer.sale_kind,
        "size_value": offer.size_value, "size_unit": offer.size_unit,
        "unit_price": offer.unit_price, "unit_price_unit": offer.unit_price_unit,
        "seen_at": offer.seen_at, "valid_until": price_valid_until(offer),
        "promo_from": offer.promo_from, "promo_until": offer.promo_until,
        "category": normalized_category(offer.category), "discount": discount, "_has_photo": is_provider_cdn(offer.image),
    })
    if grouped:
        row.update(product_group_fields(offer), review=review)
    return row


async def panel_reviews(
    database: Database, discovery: Discovery, offers: Sequence[Offer], now: datetime,
) -> dict[int, dict]:
    result = {}
    for index, row in (await database.panel_reviews(offers, now)).items():
        chain = discovery.registry[offers[index].chain]
        publisher = discovery.registry.get(chain.catalog)
        result[index] = json_fields({
            "mean": row["review_mean"], "count": int(row["review_count"]),
            "source": publisher.name if publisher is not None else chain.catalog,
            "observed_at": row["review_observed_at"],
        })
    return result


async def panel_discounts(
    database: Database, discovery: Discovery, locations: Locations, offers: Sequence[Offer], now: datetime,
    policy: DiscountPolicy, *, from_search: bool = False,
) -> dict[str, dict]:
    eligible = [offer for offer in offers if _available(offer, now)]
    if not eligible:
        return {}
    today = now.astimezone(KYIV).date()
    histories = await database.history_batch({(offer.product_key, offer.scope_id) for offer in eligible}, today,
                                             public_as_of=now, completed_only=True)
    peers = defaultdict(dict)
    comparable = [offer for offer in eligible if offer.unit_price is not None and offer.unit_price_unit is not None]
    if comparable and len(locations) > 1:
        searched = {offer.product_key: offer for offer in offers} if from_search else {}
        identities = [(offer.product_key, offer.chain, offer.ean, checked_gtin(offer.ean)) for offer in comparable]
        # Знайдену щойно пропозицію не підмінюємо старішим рядком із БД, зокрема за невідомого запасу.
        for row in await database.panel_offer_peers(locations, now, identities, list(searched)):
            peer = searched.get(row["product_key"])
            if peer is None and row["available"]:
                peer = local_offer(row)
            if peer is not None and peer.ean == row["ean"] and _available(peer, now):
                peers[row["target"]][peer.product_key] = peer
        if from_search:
            by_gtin = defaultdict(list)
            for offer in comparable:
                if gtin := checked_gtin(offer.ean):
                    by_gtin[gtin].append(offer)
            for group in by_gtin.values():
                for offer in group:
                    for peer in group:
                        if peer.chain != offer.chain:
                            peers[offer.product_key][peer.product_key] = peer

    names = {chain: discovery.registry[chain].name for chain, _, _ in locations} if peers else None
    result = {}
    for offer in eligible:
        threshold = policy.thresholds[offer.chain]
        matches = peers.get(offer.product_key)
        evaluation = evaluate(offer, histories.get((offer.product_key, offer.scope_id), ()), today=today,
                              min_real_discount=threshold, peers=matches.values() if matches else (), chain_names=names,
                              show_promotion_evidence=policy.evidence)
        discount = json_fields({
            "verdict": evaluation.verdict, "flags": evaluation.flags, "reasons": evaluation.reasons,
            "real_discount": evaluation.real_pct, "claimed_discount": evaluation.claimed_pct,
            "history_days": evaluation.history_days, "min_real_discount": threshold,
        })
        if evaluation.promotion_evidence is not None:
            discount["promotion_evidence"] = evaluation.promotion_evidence
        result[offer.product_key] = discount
    return result
