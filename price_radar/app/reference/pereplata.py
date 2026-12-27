"""Нормалізація знімка /ai/ean для прямого збору й пакетів (D3)."""

from __future__ import annotations

import json
import re
from calendar import isleap
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ..clock import KYIV
from ..package_history import checked_gtin

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from ..clock import Clock
    from ..http import HttpClient

_ROOT = "https://pereplata.com.ua/ai/ean/"
_DATA = Path(__file__).parents[1] / "data"
_ONE_DAY = timedelta(days=1)
_MONTHS = {name: i for i, name in enumerate((
    "січня", "лютого", "березня", "квітня", "травня", "червня", "липня", "серпня",
    "вересня", "жовтня", "листопада", "грудня",
), 1)}
_DATE = r"(?P<day>[0-9]{1,2})\s+(?P<month>[а-яіїєґ]+)(?:\s+(?P<year>[0-9]{4})(?:\s+року)?)?"
_UPDATE = re.compile(r"\bціни оновлено\b([^.\r\n]*)", re.IGNORECASE)
_UPDATE_DATE = re.compile(
    _DATE + r"(?:\s+о\s+(?P<hour>[0-9]{1,2}):(?P<minute>[0-9]{2}))?(?:\s+за Києвом)?",
    re.IGNORECASE,
)
_BARCODE = re.compile(r"\bштрихкод\s+([0-9]+)\b", re.IGNORECASE)
_CITY = re.compile(r"\bмережі:\s+місто\s+([^\.\r\n]+)", re.IGNORECASE)
_AMOUNT = r"(?:[0-9]{1,3}(?:[ \u00a0\u202f][0-9]{3})+|[0-9]+)(?:[,.][0-9]{2})?"
_PRICE_LINE = re.compile(r"^- +(?P<chain>[^:\n]+):\s*(?P<price>" + _AMOUNT + r")\s*₴\s*(?:\((?P<terms>[^\n]+)\))?$")
_TERMS = re.compile(r"\s*;\s*|,\s+")
_OLD_PRICE = re.compile(r"(?:без акції|звичайна ціна)\s+(" + _AMOUNT + r")\s*₴")
_PROMO_UNTIL = re.compile(_DATE)
_BULK = re.compile(r"від [0-9]+ (?:шт|кг)\s+[—–-]\s+" + _AMOUNT + r"\s*₴.*")
_BULK_TOTAL = re.compile(r"разом від " + _AMOUNT + r"\s*₴")
_FOREIGN_PRICE = re.compile(r"(?:(?<=;)|^)\s*(?i:ціна)\s+[А-ЯІЇЄҐ]")


@dataclass(frozen=True, slots=True)
class PereplataQuery:
    gtin: str
    region: str
    slug: str | None

    @property
    def url(self) -> str:
        return _ROOT + self.gtin + (f"?city={self.slug}" if self.slug else "")

    @property
    def source_scope(self) -> str:
        return f"city:{self.slug}" if self.slug else "country:ua"


@dataclass(frozen=True, slots=True)
class PereplataPoint:
    chain: str
    gtin: str
    day: date
    price: Decimal
    old_price: Decimal | None
    promo: Literal["yes", "no"]
    promo_until: date | None
    region: str
    source_scope: str
    source_url: str
    fetched_at: datetime
    source_updated_at: datetime | None
    source: str = "pereplata"
    price_kind: str = "unknown"

    @property
    def key(self) -> tuple[str, str, str, str, str, date]:
        return self.source, self.chain, self.gtin, self.source_scope, self.price_kind, self.day


@dataclass(frozen=True, slots=True)
class PereplataDiagnostic:
    reason: str
    chain: str | None = None


@dataclass(frozen=True, slots=True)
class PereplataResult:
    points: tuple[PereplataPoint, ...] = ()
    diagnostics: tuple[PereplataDiagnostic, ...] = ()


def _name(value: str) -> str:
    return " ".join(value.casefold().replace("’", "'").replace("ʼ", "'").split())


@cache
def _cities() -> dict[str, tuple[str, str]]:
    names = json.loads((_DATA / "pereplata_cities.json").read_text(encoding="utf-8"))
    return {_name(city): (city, slug) for city, slug in names.items()}


@cache
def _chains() -> dict[str, str]:
    names = json.loads((_DATA / "reference_chains.json").read_text(encoding="utf-8"))
    return {_name(label): chain for label, chain in names.items()}


def _gtin(value: str) -> str | None:
    value = value.strip()
    if len(value) not in (12, 13, 14):
        return None
    code = checked_gtin(value.zfill(13))
    return code if code != "0000000000000" else None


def pereplata_query(gtin: str, city: str | None) -> PereplataQuery:
    code = _gtin(gtin)
    if code is None:
        raise ValueError("Pereplata потребує валідний GTIN-13 або UPC-A")
    region, slug = _cities().get(_name(city) if city else "", ("Україна", None))
    return PereplataQuery(code, region, slug)


def _date_parts(match: re.Match[str]) -> tuple[int, int, int | None]:
    month = _MONTHS.get(match["month"].casefold(), 0)
    return month, int(match["day"]), int(match["year"]) if match["year"] else None


def _update(heading: str, fetched_at: datetime) -> tuple[date, datetime | None] | str:
    matches = _UPDATE.findall(heading)
    if not matches:
        return "missing_update"
    if len(matches) != 1:
        return "ambiguous_update"
    match = _UPDATE_DATE.fullmatch(matches[0].strip())
    if match is None:
        return "invalid_update"
    month, day, year = _date_parts(match)
    fetched_day = fetched_at.astimezone(KYIV).date()
    if year is None:
        year = fetched_day.year - ((month, day) > (fetched_day.month, fetched_day.day))
    try:
        updated_day = date(year, month, day)
        clock_time = time(int(match["hour"]), int(match["minute"])) if match["hour"] is not None else None
    except ValueError:
        return "invalid_update"
    if updated_day > fetched_day:
        return "future_update"
    if fetched_day - updated_day > _ONE_DAY:
        return "stale_update"
    if clock_time is None:
        return updated_day, None
    local = datetime.combine(updated_day, clock_time, KYIV)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        return "ambiguous_update"  # Години переведення київського годинника.
    updated_at = local.astimezone(UTC)
    return "future_update" if updated_at > fetched_at else (updated_day, updated_at)


def _money(text: str) -> Decimal:
    return Decimal("".join(text.split()).replace(",", "."))


def _promo_end(text: str, lower_bound: date) -> date | None:
    match = _PROMO_UNTIL.fullmatch(text)
    if match is None:
        return None
    month, day, year = _date_parts(match)
    try:
        if year is not None:
            end = date(year, month, day)
            return end if end >= lower_bound else None
        date(2000, month, day)  # Перевіряємо день і місяць, включно з 29 лютого.
    except ValueError:
        return None
    year = lower_bound.year + ((month, day) < (lower_bound.month, lower_bound.day))
    if (month, day) == (2, 29):
        while not isleap(year):
            year += 1
    return date(year, month, day)


def _conditions(text: str | None, updated_day: date) -> tuple[Literal["yes", "no"], Decimal | None, date | None] | str:
    promo: Literal["yes", "no"] = "no"
    old_price = None
    promo_until = None
    if text and _FOREIGN_PRICE.search(text):
        return "foreign_price"
    bulk = False
    for condition in _TERMS.split(_name(text)) if text else ():
        if condition == "акція" or condition.startswith("акція до "):
            promo = "yes"
            if condition != "акція":
                promo_until = _promo_end(condition.removeprefix("акція до "), updated_day - _ONE_DAY)
        elif match := _OLD_PRICE.fullmatch(condition):
            old_price = _money(match[1])
        elif _BULK.fullmatch(condition):
            bulk = True
        elif not (bulk and _BULK_TOTAL.fullmatch(condition)):
            # Незрозуміла умова може стосуватися самої ціни, а не додаткової пропозиції.
            return "unknown_price_conditions"
    return promo, old_price, promo_until


def _skipped(reason: str) -> PereplataResult:
    return PereplataResult(diagnostics=(PereplataDiagnostic(reason),))


def parse_pereplata(body: str, query: PereplataQuery, fetched_at: datetime) -> PereplataResult:
    """Перетворює тільки датовані рядки мереж. Час отримання має походити із самого знімка."""
    if fetched_at.utcoffset() is None:
        raise ValueError("Час отримання Pereplata має містити часовий пояс")
    barcodes = _BARCODE.findall(body)
    if not barcodes:
        return _skipped("missing_gtin")
    if any(_gtin(barcode) != query.gtin for barcode in barcodes):
        return _skipped("gtin_mismatch")
    cities = _CITY.findall(body)
    if query.slug and not cities:
        return _skipped("missing_region")
    if any(_name(city) != _name(query.region) for city in cities):
        return _skipped("region_mismatch")
    update = _update(body, fetched_at)
    if isinstance(update, str):
        return _skipped(update)
    updated_day, source_updated_at = update
    points: dict[str, PereplataPoint] = {}
    conflicting_chains: set[str] = set()
    diagnostics = []
    source_scope, source_url = query.source_scope, query.url
    chains = _chains()
    for line in body.splitlines():
        if not (match := _PRICE_LINE.fullmatch(line.strip())):
            continue
        name = match["chain"]
        if not (chain := chains.get(_name(name))):
            diagnostics.append(PereplataDiagnostic("unknown_chain", name))
            continue
        conditions = _conditions(match["terms"], updated_day)
        if isinstance(conditions, str):
            diagnostics.append(PereplataDiagnostic(conditions, name))
            continue
        promo, old_price, promo_until = conditions
        price = _money(match["price"])
        if price <= 0 or old_price is not None and old_price <= 0:
            diagnostics.append(PereplataDiagnostic("invalid_price", name))
            continue
        if chain in conflicting_chains:
            continue
        point = PereplataPoint(
            chain, query.gtin, updated_day, price, old_price, promo, promo_until,
            query.region, source_scope, source_url, fetched_at, source_updated_at,
        )
        if (previous := points.get(chain)) is None:
            points[chain] = point
        elif previous != point:
            del points[chain]
            conflicting_chains.add(chain)
            diagnostics.append(PereplataDiagnostic("conflicting_chain_prices", chain))
    return PereplataResult(tuple(points.values()), tuple(diagnostics))


async def fetch_pereplata(
    http: HttpClient, clock: Clock, query: PereplataQuery, *,
    before_send: Callable[[], Awaitable[None]] | None = None, browser_fallback: bool = False,
) -> PereplataResult:
    """Отримує один знімок; обмеження черги та добового бюджету контролює викликач."""
    response = await http.request("GET", query.url, single_attempt=True, before_send=before_send,
                                  browser_fallback=browser_fallback)
    fetched_at = clock.now()
    if response.status != 200:
        return _skipped(f"http_{response.status}")
    try:
        body = response.body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return _skipped("invalid_encoding")
    return parse_pereplata(body, query, fetched_at)
