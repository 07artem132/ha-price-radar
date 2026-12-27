"""Bounded D10 probe, not an importer. Run with python -m tools.kaggle_food_price_d10."""

import argparse
import csv
import io
import json
import re
import time
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation
from http.client import IncompleteRead
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from price_radar.app.normalize import gtin13

API = "https://www.kaggle.com/api/v1/datasets"
DATASET = "dimakyn/food-price"
LIMIT = 65_536
NAME = re.compile(r"(\d{4})_(\d{2})_(\d{2})_(atb|metro|silpo)\.csv", re.ASCII)
SAMPLES = (
    "2023_08_31_atb.csv", "2024_10_30_atb.csv", "2025_06_28_atb.csv", "2025_11_28_atb.csv",
    "2023_08_31_metro.csv", "2024_04_03_metro.csv", "2025_12_28_metro.csv",
    "2023_08_31_silpo.csv", "2024_04_03_silpo.csv", "2025_02_28_silpo.csv", "2025_12_28_silpo.csv",
)


def snapshot(filename):
    match = NAME.fullmatch(filename)
    if not match:
        raise ValueError("Unexpected Kaggle snapshot filename")
    year, month, day, chain = match.groups()
    return chain, date.fromisoformat(f"{year}-{month}-{day}")


def inventory_metrics(pages):
    keys, duplicates = Counter(), Counter()
    per_chain = defaultdict(set)
    total_bytes = 0
    for page in pages:
        for filename, size in page:
            key = snapshot(filename)
            if key in keys:
                duplicates[filename] += 1
            keys[key] += 1
            chain, day = key
            per_chain[chain].add(day)
            total_bytes += size

    chains = {}
    for chain, days in sorted(per_chain.items()):
        days = sorted(days)
        gaps = Counter((b - a).days for a, b in zip(days, days[1:]))
        chains[chain] = {
            "listed_days": len(days), "first": days[0].isoformat(), "last": days[-1].isoformat(),
            "unlisted_days_within_span": (days[-1] - days[0]).days + 1 - len(days),
            "adjacent_day_gaps": dict(sorted(gaps.items())),
        }
    return {
        "page_sizes": [len(page) for page in pages], "files": sum(keys.values()), "bytes": total_bytes,
        "duplicate_snapshot_keys": dict(duplicates),
        "distinct_days_all_chains": len({day for _, day in keys}), "chains": chains,
    }


def metro_gtin_candidate(raw):
    # METRO/Zakaz id, not an authoritative barcode field. Shape and checksum are only a screen.
    code = gtin13(raw)
    if code and any(c != "0" for c in code):
        total = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(code))
        if not total % 10:
            return code
    return None


def positive_price(text):
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value.is_finite() and value > 0 else None


def inspect_csv(filename, content, *, partial=False):
    chain, day = snapshot(filename)
    if partial:
        # A byte range can end inside a UTF-8 sequence, record or quoted multiline field.
        content = content[:content.rfind(b"\n") + 1]
    reader = csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True)
    header = next(reader)
    old_field = "oldPrice" if "oldPrice" in header else "old_price"
    required = {"id", "unit", "price", old_field}
    if len(header) != len(set(header)) or not required <= set(header):
        raise ValueError("Unexpected Kaggle CSV header")
    columns = {name: header.index(name) for name in required | ({"currency"} & set(header))}
    physical_lines = content.count(b"\n")
    rows, keys, units, currencies = Counter(), Counter(), Counter(), Counter()
    invalid_prices = missing_ids = malformed = boundary_errors = 0
    candidates, signatures = Counter(), defaultdict(set)
    while True:
        try:
            row = next(reader)
        except StopIteration:
            break
        except csv.Error:
            if partial and reader.line_num == physical_lines:
                boundary_errors += 1
            else:
                malformed += 1
            continue
        if len(row) != len(header):
            malformed += 1
            continue
        rows[tuple(row)] += 1
        raw, unit = row[columns["id"]], row[columns["unit"]]
        units[unit] += 1
        currency = row[columns["currency"]] if "currency" in columns else None
        if currency is not None:
            currencies[currency] += 1
        price_text = row[columns["price"]]
        price = positive_price(price_text)
        invalid_prices += price is None
        if not raw:
            missing_ids += 1
            continue
        key = raw, unit  # network and day are supplied once, by this filename
        keys[key] += 1
        old_text = row[columns[old_field]]
        signatures[key].add((price, positive_price(old_text)))
        if chain == "metro" and (candidate := metro_gtin_candidate(raw)):
            candidates[candidate] += 1

    return {
        "chain": chain, "day": day.isoformat(), "header": header, "rows": rows.total(),
        "malformed": malformed, "boundary_errors": boundary_errors,
        "distinct_source_ids": len({raw for raw, _ in keys}), "missing_ids": missing_ids,
        "full_row_repeats": rows.total() - len(rows), "repeated_key_rows": keys.total() - len(keys),
        "price_conflict_keys": sum(len(values) > 1 for values in signatures.values()),
        "invalid_price_rows": invalid_prices, "units": dict(sorted(units.items())),
        "currencies": dict(sorted(currencies.items())) if "currency" in columns else None,
        "metro_gtin_candidate_rows": candidates.total() if chain == "metro" else None,
        "distinct_metro_gtin_candidates": len(candidates) if chain == "metro" else None,
        "verified_exact_matches": None,  # no independent item/variant/scope correspondence in this probe
    }


def inspect_sample(filename, body, file_size):
    partial = len(body) < file_size
    result = {"bytes_read": len(body), "coverage": None}
    try:
        metrics = inspect_csv(filename, body, partial=partial)
    except (ValueError, StopIteration):
        return result | {"unavailable_reason": "unrecognized_csv"}
    if not metrics["rows"] and (partial or metrics["malformed"]):
        return result | {"unavailable_reason": "no_usable_rows"}
    return result | {"coverage": metrics}


class PacedRedirect(HTTPRedirectHandler):
    def __init__(self):
        self.last = 0.0

    def pace(self):
        time.sleep(max(0, 1.05 - (time.monotonic() - self.last)))
        self.last = time.monotonic()

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if url.scheme != "https" or url.hostname not in {"www.kaggle.com", "storage.googleapis.com"}:
            return None
        self.pace()
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class KaggleProbe:
    def __init__(self):
        self.redirect = PacedRedirect()
        self.opener = build_opener(self.redirect)

    def open(self, url, headers=None):
        self.redirect.pace()
        return self.opener.open(Request(url, headers=headers or {}), timeout=20)

    def get_json(self, url):
        with self.open(url) as response:
            if response.headers.get_content_type() != "application/json":
                raise ValueError("Kaggle returned non-JSON metadata")
            return json.loads(response.read(512_000))

    def list_files(self):
        pages, seen_tokens = [], set()
        url = f"{API}/list/{DATASET}"
        while True:
            data = self.get_json(url)
            pages.append([(item["name"], item["totalBytes"]) for item in data["datasetFiles"]])
            token = data.get("nextPageToken") or data.get("nextPageTokenNullable")
            if not token:
                return pages
            if token in seen_tokens:
                raise ValueError("Kaggle returned a repeated page token")
            seen_tokens.add(token)
            url = f"{API}/list/{DATASET}?{urlencode({'pageToken': token})}"

    def sample(self, filename, size, version):
        if size < 2:
            return {"http_status": None, "coverage": None, "unavailable_reason": "no_partial_range"}
        end = min(size - 1, LIMIT) - 1
        url = f"{API}/download/{DATASET}/{filename}?{urlencode({'datasetVersionNumber': version})}"
        headers = {"Range": f"bytes=0-{end}", "Accept-Encoding": "identity"}
        try:
            with self.open(url, headers) as response:
                result = {"http_status": response.status, "coverage": None}
                if (response.status != 206 or response.headers.get_content_type() != "text/csv"
                        or response.headers.get("Content-Range") != f"bytes 0-{end}/{size}"):
                    return result | {"unavailable_reason": "expected_csv_range_missing"}
                body = response.read(end + 1)
            if len(body) != end + 1:
                return result | {"unavailable_reason": "incomplete_range"}
            return result | inspect_sample(filename, body, size)
        except HTTPError as error:
            error.close()
            return {"http_status": error.code, "coverage": None, "unavailable_reason": "http_error"}
        except (URLError, TimeoutError, IncompleteRead):
            return {"http_status": None, "coverage": None, "unavailable_reason": "transport_error"}

    def run(self):
        metadata_url = f"{API}/view/{DATASET}"
        metadata = self.get_json(metadata_url)
        version = metadata["currentVersionNumber"]
        pages = self.list_files()
        if self.get_json(metadata_url)["currentVersionNumber"] != version:
            raise ValueError("Kaggle dataset revision changed during inventory")
        files = dict(item for page in pages for item in page)
        samples = {}
        paused = False
        for filename in SAMPLES:
            if paused:
                result = {"coverage": None, "unavailable_reason": "host_paused"}
            elif filename not in files:
                result = {"coverage": None, "unavailable_reason": "not_listed"}
            else:
                result = self.sample(filename, files[filename], version)
                paused = result["http_status"] in {403, 429}
            samples[filename] = result
        return {"version": version, "license_label": metadata["licenseName"],
                "inventory": inventory_metrics(pages), "samples": samples}


def replay(directory):
    inventory = json.loads((directory / "kaggle_inventory.json").read_text(encoding="utf-8"))
    samples = {
        file.name: inspect_csv(file.name, file.read_bytes())
        for file in sorted(directory.glob("*.csv"))
    }
    return {"version": inventory["version"], "inventory": inventory_metrics(inventory["pages"]),
            "projected_samples": samples}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="GET metadata and named 64 KiB CSV prefixes")
    mode.add_argument("--replay", type=Path, metavar="FIXTURE_DIRECTORY", help="audit saved sanitized projections")
    args = parser.parse_args()
    try:
        result = KaggleProbe().run() if args.live else replay(args.replay)
    except HTTPError as error:
        parser.exit(1, f"Kaggle inventory unavailable (HTTP {error.code}); no coverage measured\n")
    except (URLError, TimeoutError, IncompleteRead):
        parser.exit(1, "Kaggle inventory unavailable (transport error); no coverage measured\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
