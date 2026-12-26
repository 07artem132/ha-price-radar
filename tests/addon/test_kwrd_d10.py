import json
from pathlib import Path
import subprocess
import sys

TESTS = Path(__file__).resolve().parents[1]
FIXTURES = TESTS / "fixtures" / "kwrd"
TOOL = TESTS.parent / "tools" / "kwrd_d10.py"
ATB = "https://www.atbmarket.com/product/kava-1-kg-ambassador-majestic-v-zernah"


def inspect(*files, direct=()):
    command = [sys.executable, str(TOOL), "--as-of", "2026-12-26"]
    for url, filename in direct:
        command.extend(("--direct", url, str(FIXTURES / filename)))
    command.extend(str(FIXTURES / filename) for filename in files)
    return {card["group"]: card for card in json.loads(subprocess.check_output(command))["cards"]}


def test_recorded_group_gtin_name_match_and_chain_chart_are_not_exact():
    card = inspect("crema.html")["g2722"]
    offers = {row["chain"]: row for row in card["offers"]}
    assert offers["varus"]["rejected"] == ["name_only", "group_gtin_only"]
    assert offers["metro"]["day"] == "2026-12-09"
    assert offers["metro"]["rejected"] == ["group_gtin_only", "stale_offer"]
    assert card["exact_dated_candidates"] == card["chart"]["exact_rows"] == 0
    assert card["chart"]["series"]["silpo"] == {
        "days": 2, "first": "2026-12-24", "last": "2026-12-26", "gaps_in_card_window": 16,
    }


def test_direct_atb_page_without_gtin_does_not_validate_a_single_row():
    card = inspect("majestic.html", direct=[(ATB, "atb.html")])["g37162"]
    assert card["offers"][0]["rejected"] == ["unverified_variant"]
    assert not card["offers"][0]["identity_verified"]
    assert card["chart"]["state"] == "not_observed"


def test_verified_gtin_cannot_rescue_shared_article_or_unreliable_date():
    cards = inspect("crema.html", "synthetic_group.html",
                    direct=[("https://retailer.invalid/direct", "synthetic_direct.html")])
    synthetic = cards["synthetic"]
    shared, other_chain, incomplete, future, invalid = synthetic["offers"]
    assert shared["rejected"] == ["shared_article"]
    assert "shared_article" in cards["g2722"]["offers"][-1]["rejected"]
    assert other_chain["identity_verified"] and other_chain["day"] == "2026-12-26"
    for row in (incomplete, future, invalid):
        assert row["identity_verified"] and row["day"] is None
        assert row["rejected"] == ["unreliable_date"]
    assert synthetic["exact_dated_candidates"] == 1
