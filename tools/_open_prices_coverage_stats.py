"""Project price coverage without exporting source rows or identities."""

import json
import re
from collections import Counter, defaultdict
from datetime import date

from price_radar.app.normalize import gtin13


COUNTRY = "location_osm_address_country_code"
UKRAINE = ("UA", "Ua", "uA", "ua")
FIELDS = (
    "location_type", "location_osm_type", "location_osm_id", "location_osm_brand",
    "currency", "date", "type", "product_code", "category_tag", "price_per",
)
UNITS = frozenset({"UNIT", "KILOGRAM", "LITER"})
OSM_TYPES = frozenset({"NODE", "WAY", "RELATION"})
# Exact public retailer-brand aliases only; neither a location name nor its address is read.
BRANDS = {
    "atb": ("атб", "атб-маркет", "атб маркет", "atb", "atb market"),
    "auchan": ("ашан", "auchan"), "avrora": ("аврора", "avrora", "аврора мультимаркет"),
    "chudomarket": ("чудо маркет", "чудо-маркет", "chudo market"),
    "ekomarket": ("еко маркет", "еко-маркет", "eko market"),
    "epicentr": ("епіцентр", "епіцентр к", "epicentr", "epicenter"),
    "eva": ("eva", "ева"), "fora": ("фора", "fora"), "fozzy": ("fozzy", "фоззі"),
    "klass": ("клас", "klass"), "kopiyka": ("копійка", "kopiyka"),
    "lotok": ("лоток", "lotok"), "megamarket": ("мегамаркет", "megamarket"),
    "metro": ("метро", "metro", "metro cash & carry"), "novus": ("новус", "novus"),
    "posad": ("посад", "posad"), "rost": ("рост", "rost"),
    "rukavychka": ("рукавичка", "rukavychka"), "silpo": ("сільпо", "silpo", "сильпо"),
    "spar": ("spar", "спар"), "tavriav": ("таврія в", "таврія-в", "tavria v"),
    "torba": ("торба", "torba"), "trash": ("thrash!", "thrash! траш!", "траш!", "trash"),
    "ultramarket": ("ультрамаркет", "ultramarket"), "varus": ("варус", "varus"),
    "velmart": ("велмарт", "velmart"), "velyka-kyshenya": ("велика кишеня", "velyka kyshenya"),
    "voskhod": ("восход", "voskhod"), "vostorg": ("восторг", "vostorg"),
}
ALIAS = {alias: chain for chain, aliases in BRANDS.items() for alias in aliases}


def chain_bucket(brand):
    key = " ".join(brand.casefold().split()) if brand else ""
    return ALIAS.get(key, "unmapped_brand") if key else "no_brand"


def exact_gtin(raw):
    if not raw or not raw.strip():
        return None, "no_code"
    code = raw.strip()
    if len(code) not in (8, 12, 13, 14) or not (code.isascii() and code.isdecimal()):
        return None, "bad_format"
    if int(code) == 0 or sum(int(n) * (3 if i % 2 else 1) for i, n in enumerate(reversed(code))) % 10:
        return None, "bad_check_digit"
    normalized = gtin13(code.zfill(13)) if len(code) == 12 else gtin13(code)
    return (normalized, "exact") if normalized else (None, f"unsupported_gtin{len(code)}")


def date_counts(days):
    months = Counter(day.isoformat()[:7] for day in days)
    first, last = (min(days), max(days)) if days else (None, None)
    return {
        "first": first.isoformat() if first else None,
        "last": last.isoformat() if last else None,
        "distinct_days": len(days),
        "empty_days_between": (last - first).days + 1 - len(days) if first else 0,
        "by_month": dict(sorted(months.items())),
    }


class Coverage:
    def __init__(self):
        self.rows = Counter()
        self.currencies = defaultdict(Counter)
        self.units = defaultdict(Counter)
        self.days = defaultdict(set)
        self.dates_by_year = defaultdict(Counter)
        self.gtins = defaultdict(set)
        self.categories = defaultdict(set)
        self.places = defaultdict(set)
        self.chains = defaultdict(Counter)
        self.chain_places = defaultdict(set)
        self.chain_products = defaultdict(set)
        self.code_status = Counter()
        self.osm_types = Counter()
        self.seen_sku_days = set()
        self.ua_rows_without_osm = 0

    def add(self, row):
        osm_type, osm_id = row["location_osm_type"], row["location_osm_id"]
        if row["location_type"] != "OSM" or osm_type not in OSM_TYPES or not osm_id or osm_id < 0:
            self.ua_rows_without_osm += 1
            return
        place = (osm_type, osm_id)
        self.osm_types[osm_type] += 1
        brand = chain_bucket(row["location_osm_brand"])
        category_tag = row["category_tag"]
        gtin = None
        code = row["product_code"]
        if row["type"] == "PRODUCT" and not category_tag:
            gtin, status = exact_gtin(code)
            self.code_status[status] += 1
            kind = "exact_gtin" if gtin else "other_product"
        elif row["type"] == "CATEGORY" and category_tag and not (code and code.strip()):
            kind = "category_only"
        else:
            kind = "unresolved_type_or_fields"
        currency = row["currency"]
        if not currency:
            currency = "missing"
        elif not re.fullmatch(r"[A-Z]{3}", currency):
            currency = "invalid_format"
        unit = row["price_per"]
        if not unit:
            unit = "missing"
        elif unit not in UNITS:
            unit = "unknown"
        day = row["date"]
        if isinstance(day, str):
            try:
                day = date.fromisoformat(day)
            except ValueError:
                day = None
        self.chain_places[brand].add(place)
        self.chains[brand][kind] += 1
        self.chains[brand]["UAH"] += currency == "UAH"
        if gtin:
            self.chain_products[brand].add(gtin)
            if day and currency == "UAH":
                self.seen_sku_days.add((place, gtin, day))
        for cohort in ("all", kind):
            self.rows[cohort] += 1
            self.currencies[cohort][currency] += 1
            self.units[cohort][unit] += 1
            self.places[cohort].add(place)
            if day:
                self.days[cohort].add(day)
                self.dates_by_year[cohort][str(day.year)] += 1
            else:
                self.dates_by_year[cohort]["missing_or_invalid"] += 1
            if gtin:
                self.gtins[cohort].add(gtin)
            elif kind == "category_only":
                self.categories[cohort].add(category_tag)

    def result(self):
        return {
            "cohorts": {
                cohort: {
                    "rows": self.rows[cohort], "places": len(self.places[cohort]),
                    "currencies": self.currencies[cohort], "price_per": self.units[cohort],
                    "dates": date_counts(self.days[cohort]), "rows_by_year": self.dates_by_year[cohort],
                    "distinct_gtins": len(self.gtins[cohort]),
                    "distinct_category_tags": len(self.categories[cohort]),
                }
                for cohort in ("all", "exact_gtin", "other_product", "category_only", "unresolved_type_or_fields")
            },
            "product_code_status": self.code_status,
            "osm_type_rows": self.osm_types,
            "ua_country_without_confirmed_osm": self.ua_rows_without_osm,
            "distinct_UAH_place_GTIN_day": len(self.seen_sku_days),
            "chain_buckets": {
                brand: dict(counts) | {"places": len(self.chain_places[brand]),
                                       "distinct_gtins": len(self.chain_products[brand])}
                for brand, counts in self.chains.items()
            },
        }


def coverage_of_ukraine(rows):
    """Re-evaluate the same country and price cohorts from a small safe projection."""
    coverage = Coverage()
    selected = missing = 0
    for row in rows:
        country = row.get(COUNTRY)
        if country in UKRAINE:
            selected += 1
            coverage.add({field: row.get(field) for field in FIELDS})
        elif not country:
            missing += 1
    return coverage.result() | {
        "global_rows_without_country_code": missing, "ua_country_code_rows": selected,
    }


def analyze(dataset, selected):
    import pyarrow as pa

    coverage = Coverage()
    for group, indices in selected:
        # No pre-buffering across gaps: intervening columns may contain disallowed data.
        rows = dataset.read_row_group(group, columns=FIELDS, use_threads=False).take(pa.array(indices))
        for row in rows.to_pylist():
            coverage.add(row)
    return coverage.result()


def report(dataset, source, selected, missing, read):
    result = analyze(dataset, selected)
    metadata = {
        "global_rows": dataset.metadata.num_rows,
        "global_rows_without_country_code": missing,
        "ua_country_code_rows": sum(len(rows) for _, rows in selected),
        "row_groups": dataset.num_row_groups,
        "row_groups_country_read": read,
        "row_groups_detail_read": len(selected),
        "http_requests": source.requests,
        "http_range_bytes": source.bytes,
        "parquet_file_bytes": source.size,
    }
    print(json.dumps(metadata | result, sort_keys=True, indent=2))
