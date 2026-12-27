import io
import json
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from tools._open_prices_coverage_stats import coverage_of_ukraine

FIXTURE = Path(__file__).parents[1] / "fixtures/reference/open_prices/projection_examples.json"


def test_open_prices_projection_keeps_territories_and_categories_apart():
    rows = json.loads(FIXTURE.read_text(encoding="utf-8"))
    result = coverage_of_ukraine(rows)
    assert result["global_rows_without_country_code"] == 2
    assert result["ua_country_code_rows"] == 9
    assert result["ua_country_without_confirmed_osm"] == 1
    cohorts = result["cohorts"]
    exact = cohorts["exact_gtin"]
    # UPC-A and its zero-prefixed GTIN-14 collapse in-place. The Way with the
    # same number is not that Node; missing/foreign geography never joins UA.
    assert (exact["rows"], exact["distinct_gtins"], exact["places"]) == (3, 2, 2)
    assert exact["dates"]["empty_days_between"] == 1
    assert exact["price_per"] == {"missing": 2, "UNIT": 1}
    assert result["distinct_UAH_place_GTIN_day"] == 1
    assert result["product_code_status"] == {"exact": 3, "bad_check_digit": 1, "unsupported_gtin8": 1}
    assert cohorts["all"]["currencies"] == {"UAH": 6, "EUR": 1, "missing": 1}
    category = cohorts["category_only"]
    assert category["rows"] == 2 and category["distinct_gtins"] == 0
    assert category["price_per"] == {"missing": 1, "KILOGRAM": 1}
    assert category["rows_by_year"] == {"2025": 1, "missing_or_invalid": 1}
    assert result["chain_buckets"]["no_brand"]["category_only"] == 1
    assert result["chain_buckets"]["unmapped_brand"]["category_only"] == 1


def test_projected_parquet_matches_offline_country_filter():
    from tools._open_prices_coverage_stats import analyze
    from tools.open_prices_coverage import select_ukraine

    rows = json.loads(FIXTURE.read_text(encoding="utf-8"))
    parquet = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), parquet, row_group_size=3)
    dataset = pq.ParquetFile(parquet, pre_buffer=False)
    selected, no_country, _ = select_ukraine(dataset)

    assert analyze(dataset, selected) | {
        "ua_country_code_rows": sum(len(indices) for _, indices in selected),
        "global_rows_without_country_code": no_country,
    } == coverage_of_ukraine(rows)
