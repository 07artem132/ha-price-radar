import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import permutations
from pathlib import Path

import pytest

from price_radar.app.clock import KYIV
from price_radar.app.history.contract import (
    DailyFacts,
    DailyPoint,
    DailyQuantityOffer,
    DailyQuantityTerm,
    QuantityTier,
    daily_is_retained,
    merge_daily,
    online_product_id,
)
from price_radar.app.quantity_offers import PublicQuantityOffer, QuantityTerm


_SAMPLE = Path(__file__).parents[1] / "fixtures" / "history" / "daily-v1.json"


@pytest.fixture(scope="module")
def sample():
    return json.loads(_SAMPLE.read_text(encoding="utf-8"))


def _price(row):
    assert row["type"] == "price"
    quantity = row["public_quantity"]
    point = DailyPoint(
        row["product_key"], row["scope_id"],
        DailyFacts(
            price=Decimal(row["price"]),
            old_price=Decimal(row["old_price"]) if row["old_price"] is not None else None,
            seen_at=datetime.fromisoformat(row["seen_at"]),
            from_mcp=row["from_mcp"], winner_source=row["winner_source"],
            conditional_offer=row["conditional_offer"], unit_price_unit=row["unit_price_unit"],
            package=row["package"],
            public_quantity=DailyQuantityOffer(quantity["text"], tuple(
                DailyQuantityTerm(term["kind"], term["unit"],
                                  Decimal(term["threshold"]) if term["threshold"] is not None else None,
                                  term["max_bundles"])
                for term in quantity["terms"]
            )) if quantity is not None else None,
        ),
        watch_seen=row["watch_seen"], catalog_seen=row["catalog_seen"],
    )
    assert point.day == date.fromisoformat(row["day"])
    return point


@pytest.mark.parametrize("reverse", [False, True])
def test_public_package_wins_over_later_mcp(sample, reverse):
    _, card, own, other, reference = sample["archive_rows"]
    contributions = [_price(sample["observations"][name]) for name in ("catalog", "watch_mcp")]
    if reverse:
        contributions.reverse()
    result = merge_daily(*contributions)
    expected = _price(own)
    assert not result.conflict
    assert result.point == expected
    assert expected.facts.seen_at == datetime(2026, 12, 14, 22, 0, 0, 123456, tzinfo=UTC)
    assert expected.key == (card["product_key"], "kyiv-01", date(2026, 12, 15))
    assert (card["size_value"], expected.facts.package["size_value"]) == ("850", "900")
    assert card["ean"] == expected.facts.package["gtin"] == other["package"]["gtin"] == reference["gtin"]
    assert reference["type"] == "reference" and "product_key" not in reference
    assert _price(other).key == (expected.product_key, "lviv-02", expected.day)
    with pytest.raises(ValueError, match="daily_key_mismatch"):
        merge_daily(result.point, _price(other))


def test_priorities_and_null_winner_fields_do_not_depend_on_order(sample):
    inputs = [_price(sample["observations"][name]) for name in ("watch_public_tie", "catalog", "watch_mcp")]
    expected = replace(inputs[0], catalog_seen=True)
    for order in permutations(inputs):
        point = None
        for incoming in order:
            result = merge_daily(point, incoming)
            assert not result.conflict
            point = result.point
        assert point == expected  # No old_price, condition or package attributes copied from losers.


@pytest.mark.parametrize(("new_source", "elapsed_us", "old_source", "new_wins"), [
    ("catalog", 1, "watch", True),
    ("catalog", 0, "watch", False),
    ("catalog", 0, "unknown", True),
])
def test_exact_moment_precedes_source_within_same_trust(sample, new_source, elapsed_us, old_source, new_wins):
    base = _price(sample["observations"]["watch_mcp"])
    first = replace(base, facts=replace(base.facts, winner_source=old_source))
    second = replace(base, facts=replace(base.facts, winner_source=new_source, price=Decimal("42.01"),
                                         seen_at=base.facts.seen_at + timedelta(microseconds=elapsed_us)))
    for existing, incoming in ((first, second), (second, first)):
        result = merge_daily(existing, incoming)
        assert not result.conflict
        assert result.point == (second if new_wins else first)


@pytest.mark.parametrize("reverse", [False, True])
def test_equal_rank_repeat_and_conflict_preserve_first_winner(sample, reverse):
    left = _price(sample["observations"]["catalog"])
    right = _price(sample["observations"]["catalog_conflict"])
    first, different = (right, left) if reverse else (left, right)
    same_facts = replace(first, watch_seen=True, catalog_seen=True)
    repeat = merge_daily(first, same_facts)
    assert not repeat.conflict
    assert repeat.point == same_facts
    conflict = merge_daily(first, different)
    assert conflict.conflict
    assert conflict.point == same_facts
    assert not merge_daily(conflict.point, first).conflict


def test_unknown_provenance_is_not_public_even_if_mcp_flag_is_false(sample):
    public = _price(sample["observations"]["catalog"])
    mcp = _price(sample["observations"]["watch_mcp"])
    unknown = replace(mcp, facts=replace(mcp.facts, from_mcp=False, winner_source="unknown"))
    for first, second in ((public, unknown), (unknown, public)):
        result = merge_daily(first, second)
        assert not result.conflict
        assert result.point == replace(public, watch_seen=True)


def test_fall_dst_fold_uses_the_instant_not_the_wall_time(sample):
    base = _price(sample["observations"]["catalog"])
    wall_time = datetime(2026, 10, 25, 3, 25, tzinfo=KYIV)
    earlier = replace(base, facts=replace(base.facts, seen_at=wall_time))
    later = replace(base, facts=replace(base.facts, seen_at=wall_time.replace(fold=1), price=Decimal("93.10")))
    assert earlier.key == later.key
    assert merge_daily(earlier, later).point == merge_daily(later, earlier).point == later


def test_quantity_conditions_do_not_supply_a_price_or_an_expiry(sample):
    point = _price(sample["observations"]["catalog"])
    until = point.facts.seen_at + timedelta(days=1)
    offer = PublicQuantityOffer("2+1", (QuantityTerm("two_plus_one", "piece", until, max_bundles=1),))
    postponed = replace(offer, terms=(replace(offer.terms[0], until=until + timedelta(days=2)),))
    condition = DailyQuantityOffer.from_public(offer)
    assert condition == DailyQuantityOffer.from_public(postponed) == point.facts.public_quantity
    changed_condition = replace(point, facts=replace(point.facts, public_quantity=replace(condition, terms=(
        replace(condition.terms[0], max_bundles=2),
    ))))
    result = merge_daily(point, changed_condition)
    assert result.conflict
    assert result.point == point
    assert result.point.facts.price == Decimal("105.25")


@pytest.mark.parametrize("reverse", [False, True])
def test_retention_uses_both_merged_memberships(sample, reverse):
    catalog = _price(sample["observations"]["catalog"])
    watch = _price(sample["observations"]["watch_mcp"])
    today = catalog.day + timedelta(days=120)
    assert not daily_is_retained(catalog, today=today, catalog_days=91, watch_days=365)
    first, second = (watch, catalog) if reverse else (catalog, watch)
    merged = merge_daily(first, second).point
    assert daily_is_retained(merged, today=today, catalog_days=91, watch_days=365)
    assert daily_is_retained(merged, today=today, catalog_days=365, watch_days=91)
    assert daily_is_retained(merged, today=today, catalog_days=91)
    assert not daily_is_retained(merged, today=today, catalog_days=91, watch_days=91)
    assert daily_is_retained(catalog, today=catalog.day + timedelta(days=90), catalog_days=91)
    assert not daily_is_retained(catalog, today=catalog.day + timedelta(days=91), catalog_days=91)


def test_online_key_matches_golden_utf8_and_keeps_seller_listing_variant_distinct(sample):
    vectors = sample["online_keys"]
    ids = [online_product_id(*item["ids"]) for item in vectors]
    assert ids == [item["product_id"] for item in vectors]
    assert len(set(ids)) == len(vectors)
    assert online_product_id(*json.loads(r'["\u00e9","001",null]')) == ids[0]


def test_four_offers_of_one_card_keep_separate_histories(sample):
    local = _price(sample["archive_rows"][2])
    online = [DailyPoint(f"{item['source']}:{online_product_id(*item['ids'])}", "*",
                         DailyFacts(price=Decimal(item["price"]), old_price=None, seen_at=local.facts.seen_at,
                                    from_mcp=False, winner_source="catalog"),
                         watch_seen=False, catalog_seen=True)
              for item in sample["online_offers"]]
    histories = {row.key: merge_daily(None, row).point.facts.price for row in (local, *online)}
    assert histories == {
        ("silpo:milk-001", "kyiv-01", local.day): Decimal("105.25"),
        ("market:v1.WyLDqSIsIjAwMSIsbnVsbF0", "*", local.day): Decimal("110.15"),
        ("market:v1.WyLDqSIsImE6YiIsInYiXQ", "*", local.day): Decimal("108.05"),
        ("market:v1.WyLRltC90YjQuNC5OtC_0YDQvtC00LDQstC10YbRjCIsIjAwMSIsbnVsbF0", "*", local.day): Decimal("113.90"),
    }


def test_wholesale_threshold_changes_without_repricing_retail(sample):
    tiers = tuple(QuantityTier(
        minimum=Decimal(row["minimum"]), maximum=Decimal(row["maximum"]) if row["maximum"] else None,
        step=Decimal(row["step"]), unit=row["unit"], pack_size=Decimal(row["pack_size"]),
        price=Decimal(row["price"]), mode=row["mode"],
    ) for row in sample["quantity_terms"])
    facts = DailyFacts(price=Decimal("95"), old_price=None, seen_at=datetime(2026, 12, 15, 8, tzinfo=UTC),
                       from_mcp=False, winner_source="catalog", quantity_terms=tiers)
    point = DailyPoint("market:" + sample["online_keys"][0]["product_id"], "*", facts, False, True)
    revised = (replace(tiers[0], maximum=Decimal(19)), replace(tiers[1], minimum=Decimal(20)))
    other = replace(point, facts=replace(facts, quantity_terms=revised))
    for first, second in ((point, other), (other, point)):
        result = merge_daily(first, second)
        assert result.conflict and result.point == first
    later = replace(other, facts=replace(other.facts, seen_at=facts.seen_at + timedelta(minutes=5)))
    for first, second in ((point, later), (later, point)):
        result = merge_daily(first, second)
        assert not result.conflict and result.point == later
    no_terms = replace(later, facts=replace(facts, seen_at=facts.seen_at + timedelta(hours=1), quantity_terms=()))
    assert not merge_daily(later, no_terms).point.facts.quantity_terms
    with pytest.raises(ValueError, match="invalid_quantity_tiers"):
        replace(facts, quantity_terms=(revised[0], tiers[1]))


def test_invalid_bulk_conditions_cannot_become_retail_prices():
    tier = QuantityTier(minimum=Decimal(12), maximum=None, unit="piece", step=Decimal(1),
                        pack_size=Decimal(1), price=Decimal(80), mode="all")
    for change in ({"minimum": Decimal("1.5")}, {"step": Decimal(0)}, {"maximum": Decimal(11)},
                   {"price": Decimal("NaN")}, {"pack_size": Decimal(-1)}, {"mode": "unknown"}):
        with pytest.raises(ValueError, match="invalid_quantity_tier"):
            replace(tier, **change)


def test_online_key_does_not_fold_case_or_truncate_long_ids():
    listing = "n" * 2048
    keys = {online_product_id("Seller", listing + suffix, variant)
            for suffix, variant in (("A", "v"), ("B", "v"), ("A", "V"))}
    assert len(keys) == 3


@pytest.mark.parametrize("ids", [(None, "listing", None), ("seller", "", None), ("seller", 1, None),
                                ("seller", "listing", ""), ("seller", "listing", 1)])
def test_online_key_rejects_incomplete_or_non_string_ids(ids):
    with pytest.raises(ValueError, match="invalid_online_id"):
        online_product_id(*ids)
