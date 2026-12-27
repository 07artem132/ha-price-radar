#!/usr/bin/env python3
"""D10: verify a bounded Derzhstat SDMX sample, not an importer."""

import argparse
import csv
import io
import json
import re
import time
import xml.etree.ElementTree as ET
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures/reference/derzhstat"
API = "https://stat.gov.ua/sdmx/workspaces/default:integration/registry/sdmx/3.0"
FLOW = "DF_PRICE_CHANGE_CONSUMER_GOODS_SERVICE"
UA, KYIV, DONETSK = "UA00000000000000000", "UA80000000000093317", "UA14000000000091971"
MILK, EGGS = "01_1_4_1_59", "01_1_4_7_73"
KEY = ("REGION", "GOODS_SERVICES_TYPE", "TIME_PERIOD")
COLUMNS = (*KEY, "STRUCTURE_ID", "ACTION", "INDICATOR", "BASE_PERIOD", "FREQ",
           "OBS_VALUE", "UNITS_OF_MEASURE", "SCALE", "DECIMALS_DISPLAYED", "OBS_FLAG",
           "UPDATED", "NOTES_TS", "NOTES_OBS")
SLICES = (
    (UA, MILK, "2025-M01", "2025-M02", "2025-M03"),
    (KYIV, MILK, "2025-M01", "2025-M02", "2025-M03"),
    (DONETSK, MILK, "2022-M01", "2022-M02", "2022-M03", "2022-M04", "2022-M05", "2022-M06"),
    (UA, EGGS, "2025-M01"),
    (UA, MILK, "2022-M03", "2022-M04"),
)
CODELISTS = {
    "CL_PRICE_CHANGE_CONSUMER_GOODS_SERVICE_TYPE/1.3.2": (MILK, EGGS),
    "CL_KATOTTG/1.2.19": (UA, KYIV, DONETSK),
    "CL_UNITS_OF_MEASURE/1.39.1": ("2680", "2510"),
    "CL_UNIT_MULT_UA/1.1.1": ("0",),
}
CSV_TYPE = "text/csv"
XML_DATA = "application/vnd.sdmx.data+xml"
XML_STRUCTURE = "application/vnd.sdmx.structure+xml"
XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def data_url(region, representative, *periods, **params):
    period_filter = f"eq:{periods[0]}" if len(periods) == 1 else f"ge:{periods[0]}+le:{periods[-1]}"
    query = urlencode({"c[TIME_PERIOD]": period_filter, **params})
    return f"{API}/data/dataflow/SSSU/{FLOW}/~/AVG_CONS_PRCS._Z.{region}.{representative}.M?{query}"


def read_rows(text):
    reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
    require(set(COLUMNS) <= set(reader.fieldnames or ()), "Missing SDMX CSV fields")
    return [{field: row[field] for field in COLUMNS} for row in reader]


def read_history(text):
    result = []
    for dataset in ET.fromstring(text).findall(".//{*}DataSet"):
        updated = dataset.findtext("./{*}Atts/{*}Comp[@id='UPDATED']/{*}Value")
        for series in dataset.findall("./{*}Series"):
            for obs in series.findall("./{*}Obs"):
                result.append({
                    "action": dataset.get("action"), "validFromDate": dataset.get("validFromDate"),
                    "validToDate": dataset.get("validToDate"), "UPDATED": updated,
                    **series.attrib, **obs.attrib,
                })
    return result


def check(rows, codes, history):
    points = {}
    seen = set()
    for row in rows:
        key = tuple(row[field] for field in KEY)
        require(key not in seen, f"Duplicate observation key: {key}")
        seen.add(key)
        region, representative, period = key
        require((row["INDICATOR"], row["BASE_PERIOD"], row["FREQ"]) == ("AVG_CONS_PRCS", "_Z", "M")
                and re.fullmatch(r"[0-9]{4}-M(?:0[1-9]|1[0-2])", period), f"Not a monthly price: {key}")
        require(row["STRUCTURE_ID"] == f"SSSU:{FLOW}(27.2.0)" and row["ACTION"] == "R"
                and row["UPDATED"] == "14.12.2026", f"Unexpected publication metadata: {key}")
        unit = "2680" if representative == MILK else "2510"
        require((row["UNITS_OF_MEASURE"], row["SCALE"], row["DECIMALS_DISPLAYED"], row["OBS_FLAG"])
                == (unit, "0", "2", "") and region in codes["CL_KATOTTG/1.2.19"],
                f"Unexpected unit, scale, flag or territory: {key}")
        require("per unit of measurement are given in UAH" in row["NOTES_TS"]
                and "published earlier is not reviewed" in row["NOTES_TS"], f"Unexpected source notes: {key}")
        if row["OBS_VALUE"] == "":
            require(row["NOTES_OBS"] == "Not available.", f"Unexpected blank value: {key}")
        else:
            points[key] = Decimal(row["OBS_VALUE"]).scaleb(int(row["SCALE"]))

    expected = {(region, rep, m) for region, rep, *months in SLICES for m in months}
    require(seen == expected, "Response keys do not match the sampled cells")
    require(seen - points.keys() == {(DONETSK, MILK, f"2022-M0{m}") for m in (4, 5, 6)},
            "A gap was lost, filled or assigned to the wrong territory")
    for (region, rep, *months), values in zip(SLICES, (
        ("45.89", "46.25", "47.15"),
        ("49.63", "49.76", "52.23"),
        ("28.59", "29.76", "30.88", None, None, None),
        ("49.39",),
        ("30.53", "31.46"),
    ), strict=True):
        for month, value in zip(months, values, strict=True):
            key = (region, rep, month)
            require(points.get(key) == (None if value is None else Decimal(value)), f"Wrong price for {key}")
    require(codes["CL_UNITS_OF_MEASURE/1.39.1"] == {"2680": "1000 г", "2510": "Десяток"}
            and codes["CL_UNIT_MULT_UA/1.1.1"] == {"0": "Одиниці"}
            and codes["CL_KATOTTG/1.2.19"] == {UA: "Україна", KYIV: "Київ", DONETSK: "Донецька"}
            and codes["CL_PRICE_CHANGE_CONSUMER_GOODS_SERVICE_TYPE/1.3.2"]
            == {MILK: "Молоко пастеризоване жирністю до 2,6% включно", EGGS: "Яйця"},
            "Official codelist labels differ from the evidence")
    require(history == [{
        "action": "Replace", "validFromDate": None, "validToDate": None, "UPDATED": "14.12.2026",
        "INDICATOR": "AVG_CONS_PRCS", "BASE_PERIOD": "_Z", "FREQ": "M", "REGION": UA,
        "GOODS_SERVICES_TYPE": MILK, "UNITS_OF_MEASURE": "2680", "DECIMALS_DISPLAYED": "2",
        "SCALE": "0", "TIME_PERIOD": "2025-M01", "OBS_VALUE": "45.89",
    }], "Unexpected revision evidence; do not infer revisions from the dataset date")
    print(f"{len(seen)} SDMX cells; {len(points)} monthly prices, {len(seen) - len(points)} gaps; "
          "2 representatives, 3 territories; revision history not demonstrated")


def fetch_sample():
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    opener = build_opener(NoRedirect())
    next_request = time.monotonic()

    def get(url, media_type):
        nonlocal next_request
        time.sleep(max(0, next_request - time.monotonic()))
        accept = media_type if media_type == CSV_TYPE else f"{media_type};version=3.0.0"
        with opener.open(Request(url, headers={"Accept": accept}), timeout=15) as reply:
            require(reply.headers.get_content_type() == media_type, f"Unexpected Content-Type at {url}")
            limit = 128 * 1024
            data = reply.read(limit + 1)
            require(len(data) <= limit, f"Response exceeds sample limit at {url}")
            print(f"HTTP {reply.status} {len(data)} B {url}")
        next_request = time.monotonic() + 1
        return data.decode("utf-8-sig")

    rows = []
    for region, rep, *periods in SLICES:
        rows.extend(read_rows(get(data_url(region, rep, *periods), CSV_TYPE)))
    codes = {}
    for codelist, ids in CODELISTS.items():
        url = f"{API}/structure/codelist/SSSU/{codelist}/{','.join(ids)}"
        root = ET.fromstring(get(url, XML_STRUCTURE))
        codes[codelist] = {code.get("id"): name.text for code in root.findall(".//{*}Code")
                           if code.get("id") in ids for name in code.findall("./{*}Name")
                           if name.get(XML_LANG) == "uk"}
    history = read_history(get(data_url(UA, MILK, "2025-M01", includeHistory="true"), XML_DATA))
    return rows, codes, history


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="also compare 10 bounded public GETs to the saved sample")
    args = parser.parse_args()
    try:
        saved = (read_rows((FIXTURES / "prices.csv").read_text(encoding="utf-8")),
                 json.loads((FIXTURES / "codelists.json").read_text(encoding="utf-8")),
                 read_history((FIXTURES / "history.xml").read_text(encoding="utf-8")))
        check(*saved)
        if args.live:
            live = fetch_sample()
            require(sorted(live[0], key=lambda row: tuple(row[k] for k in KEY))
                    == sorted(saved[0], key=lambda row: tuple(row[k] for k in KEY))
                    and live[1:] == saved[1:], "Live sample differs; investigate before replacing the evidence")
            print("Live SDMX sample matches the saved evidence")
    except (ArithmeticError, OSError, ValueError, ET.ParseError, csv.Error) as exc:
        parser.exit(1, f"Derzhstat D10: {exc}\n")


if __name__ == "__main__":
    main()
