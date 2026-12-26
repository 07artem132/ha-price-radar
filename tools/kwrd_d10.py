"""Inspect saved public Kwrd HTML; emit diagnostics, never archive rows."""

import argparse
from collections import defaultdict
from datetime import date
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

VERSION = "kwrd-d10/v1"
FLIGHT = re.compile(r"self\.__next_f\.push\((.*)\)", re.S)
CODE = re.compile(r"(?:[0-9]{8}|[0-9]{12,14})")
DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.products = []
        self.groups = []
        self.points = None
        self.script = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "script" and not any(key == "src" for key, _ in attrs):
            self.script = dict(attrs).get("type", "")

    def handle_endtag(self, tag):
        if tag == "script":
            self.script = None

    def handle_data(self, data):
        if self.script == "application/ld+json":
            for obj in objects(json.loads(data)):
                if obj.get("@type") == "Product":
                    self.products.append(obj)
        elif self.script == "" and (match := FLIGHT.fullmatch(data.strip())):
            frame = json.loads(match[1])
            if len(frame) != 2 or frame[0] != 1:
                return
            for line in frame[1].splitlines():
                _, _, payload = line.partition(":")
                if not payload.startswith(("[", "{")):
                    continue
                for obj in objects(json.loads(payload)):
                    if "groupKey" in obj and "offers" in obj:
                        self.groups.append((obj["groupKey"], obj["offers"]))
                    if "points" in obj:
                        if self.points is not None:
                            raise ValueError("multiple Kwrd chart payloads")
                        self.points = obj["points"]


def objects(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from objects(child)


def day(value, as_of):
    if isinstance(value, str) and DAY.fullmatch(value):
        try:
            parsed = date.fromisoformat(value)
        except ValueError:
            return None
        return parsed if parsed <= as_of else None
    return None


def gtin(value):
    if isinstance(value, str) and CODE.fullmatch(value) and int(value):
        total = sum(int(digit) * (3 if index % 2 else 1)
                    for index, digit in enumerate(reversed(value)))
        if total % 10 == 0:
            return value.zfill(14)
    return None


def product_codes(page):
    return {code for product in page.products
            for field in ("gtin", "gtin8", "gtin12", "gtin13", "gtin14")
            if (code := gtin(product.get(field)))}


def history(points, as_of):
    if points is None:
        return {"state": "not_observed", "exact_rows": 0}
    dates = defaultdict(set)
    invalid = duplicates = 0
    for point in points:
        chain = point.get("chain")
        when = day(point.get("date"), as_of)
        price = point.get("price_kop")
        if not chain or not when or type(price) is not int or price <= 0:
            invalid += 1
            continue
        if when in dates[chain]:
            duplicates += 1
        dates[chain].add(when)
    series = {}
    if dates:
        first = min(map(min, dates.values()))
        last = max(map(max, dates.values()))
        for chain, days in sorted(dates.items()):
            series[chain] = {"days": len(days), "first": min(days).isoformat(),
                             "last": max(days).isoformat(),
                             "gaps_in_card_window": (last - first).days + 1 - len(days)}
    return {"state": "observed", "rows": len(points), "invalid": invalid, "repeated_chain_day": duplicates,
            "series": series, "exact_rows": 0}


def analyze(pages, direct, as_of):
    groups_by_article = defaultdict(set)
    cards = []
    for page in pages:
        if len(page.groups) != 1:
            raise ValueError("Kwrd offer group missing or ambiguous; check the HTML format")
        group, offers = page.groups[0]
        cards.append((group, offers, product_codes(page), history(page.points, as_of)))
        for offer in offers:
            if offer.get("chain") and offer.get("product_id"):
                groups_by_article[offer["chain"], offer["product_id"]].add(group)

    for group, offers, codes, chart in cards:
        diagnostics = []
        for offer in offers:
            chain, article = offer.get("chain"), offer.get("product_id")
            method, url = offer.get("match_method"), offer.get("url")
            when = day(offer.get("price_date"), as_of)
            evidence = direct.get(url, set())
            reasons = []
            if not chain or not article:
                reasons.append("missing_article")
            if len(groups_by_article.get((chain, article), ())) > 1:
                reasons.append("shared_article")
            if method == "fuzzy":
                reasons.append("name_only")
            elif method not in {"gtin", "single"}:
                reasons.append("unknown_match_method")
            if len(evidence) != 1:
                reasons.append("group_gtin_only" if codes else "unverified_variant")
            elif codes and evidence != codes:
                reasons.append("conflicting_gtin")
            elif method == "gtin" and not codes:
                reasons.append("missing_group_target")
            identity_verified = not reasons
            if not when:
                reasons.append("unreliable_date")
            if offer.get("stale") is not False:
                reasons.append("stale_offer" if offer.get("stale") is True else "unknown_freshness")
            price = offer.get("price_kop")
            if type(price) is not int or price <= 0 or not offer.get("unit"):
                reasons.append("missing_price_or_unit")
            diagnostics.append({"chain": chain, "article": article, "url": url, "method": method,
                                "scope": offer.get("price_scope"), "day": when.isoformat() if when else None,
                                "identity_verified": identity_verified,
                                "rejected": reasons})
        yield {"group": group, "group_gtins": sorted(codes), "offers": diagnostics,
               "chart": chart, "exact_dated_candidates": sum(not r["rejected"] for r in diagnostics)}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--as-of", type=date.fromisoformat, required=True, help="local date of the HTTP probe")
    cli.add_argument("--direct", nargs=2, action="append", default=[], metavar=("URL", "HTML"),
                     help="official retailer HTML saved from that exact offer link")
    cli.add_argument("html", nargs="+", type=Path, help="saved Kwrd card HTML files")
    args = cli.parse_args()
    try:
        direct = {}
        for url, path in args.direct:
            if urlsplit(url).scheme != "https" or not urlsplit(url).hostname or url in direct:
                cli.error("--direct needs a unique HTTPS offer URL")
            page = Page(Path(path).read_text(encoding="utf-8"))
            direct[url] = product_codes(page) if len(page.products) == 1 else set()
        pages = (Page(path.read_text(encoding="utf-8")) for path in args.html)
        cards = list(analyze(pages, direct, args.as_of))
    except (OSError, ValueError, TypeError) as exc:
        cli.error(str(exc))
    print(json.dumps({"version": VERSION, "cards": cards}, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
