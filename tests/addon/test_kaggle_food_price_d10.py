from pathlib import Path

from tools.kaggle_food_price_d10 import inspect_sample, replay

KAGGLE = Path(__file__).parents[1] / "fixtures" / "reference" / "kaggle"


def test_kaggle_snapshot_days_are_not_daily_coverage():
    inventory = replay(KAGGLE)["inventory"]
    assert inventory["page_sizes"] == [20, 20, 20, 13]
    assert inventory["distinct_days_all_chains"] == 28
    assert inventory["duplicate_snapshot_keys"] == {}
    atb = inventory["chains"]["atb"]
    assert atb["last"] == "2025-11-28"
    assert atb["unlisted_days_within_span"] == 801
    assert atb["adjacent_day_gaps"][241] == 1
    silpo = inventory["chains"]["silpo"]
    assert silpo["last"] == "2025-12-28"
    assert silpo["unlisted_days_within_span"] == 824


def test_kaggle_replays_distinct_csv_formats_and_keeps_unknowns():
    files = replay(KAGGLE)["projected_samples"]
    atb = files["2023_08_31_atb.csv"]
    assert atb["units"] == {"/кг": 1, "/шт": 2}
    assert atb["distinct_source_ids"] == 2
    assert atb["full_row_repeats"] == atb["repeated_key_rows"] == 1
    assert files["2025_11_28_atb.csv"]["currencies"] == {"грн": 2}

    silpo = files["2023_08_31_silpo.csv"]
    assert silpo["units"] == {"100г": 2, "250г": 1}
    assert silpo["currencies"] is None
    assert silpo["malformed"] == 1
    assert files["2025_12_28_silpo.csv"]["units"].get("130мл") == 1

    metro = files["2023_08_31_metro.csv"]
    assert metro["distinct_source_ids"] == 2
    assert metro["distinct_metro_gtin_candidates"] == 1  # padded code, not the namespaced id
    assert metro["verified_exact_matches"] is None
    conflict = files["2025_12_28_metro.csv"]
    assert conflict["repeated_key_rows"] == 1
    assert conflict["full_row_repeats"] == 0
    assert conflict["price_conflict_keys"] == 1


def test_kaggle_unreadable_prefix_does_not_claim_zero_rows():
    filename = "2023_08_31_silpo.csv"
    header, *_, ragged = (KAGGLE / filename).read_bytes().splitlines(keepends=True)
    assert inspect_sample(filename, header, len(header) + 1)["coverage"] is None
    bad_csv = header + ragged
    assert inspect_sample(filename, bad_csv, len(bad_csv))["coverage"] is None
    empty_csv = inspect_sample(filename, header, len(header))
    assert empty_csv["coverage"]["rows"] == 0
