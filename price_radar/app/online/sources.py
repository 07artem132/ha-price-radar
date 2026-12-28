"""Вибіркові публічні онлайн-спостереження, не знімок повного каталогу."""

import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from html.parser import HTMLParser
from typing import Literal, Protocol
from urllib.parse import urlsplit

import aiohttp

from ..catalog.scope import Decision
from ..history.contract import QuantityTier, online_product_id
from ..http import HttpResponse

MAX_STOREFRONT_DETAILS = 3
Availability = Literal["in_stock", "out_of_stock", "unknown"]
SelectionStatus = Literal[
    "observed", "partial", "unknown_availability", "not_seen", "closed", "unsupported", "format_changed", "unavailable"
]


@dataclass(frozen=True, slots=True)
class OnlineTarget:
    kind: Literal["product", "category", "listing"]
    key: str
    # Необов’язковий ключ списку, в якому шукати точний товар або оголошення.
    category: str | None = None

    @property
    def section(self) -> str | None:
        return self.key if self.kind == "category" else self.category


@dataclass(frozen=True, slots=True, kw_only=True)
class OnlineObservation:
    source: str
    seller_id: str
    listing_id: str
    variant_id: str | None
    title: str
    url: str
    price_kop: int
    availability: Availability
    observed_at: datetime
    package_count: int | None = None
    image: str | None = None
    gtin: str | None = None
    category: str | None = None
    condition: Literal["new", "used", "unknown"] = "unknown"
    complete: bool | None = None
    stock_qty: int | None = None
    quantity_terms: tuple[QuantityTier, ...] = ()
    valid_until: datetime | None = None

    @property
    def product_id(self) -> str:
        return online_product_id(self.seller_id, self.listing_id, self.variant_id)

    @property
    def product_key(self) -> str:
        return f"{self.source}:{self.product_id}"

    @property
    def scope_id(self) -> str:
        return "*"


@dataclass(frozen=True, slots=True)
class OnlineSelection:
    """Лічильники лише для вибраної цілі; ні пропуск, ні 404 не означають закриття.

    «observed» підтверджує отримані записи, а не повноту списку.
    """

    target: OnlineTarget
    status: SelectionStatus
    observations: tuple[OnlineObservation, ...] = ()
    inspected: int = 0
    unresolved: int = 0
    closed_key: str | None = None
    skipped: tuple[Decision, ...] = ()
    # Точна картка, перевірена за списком, для адресного обліку й причин.
    detail_url: str | None = None


class OnlineSource(Protocol):
    source: str

    @staticmethod
    def supports(target: OnlineTarget) -> bool: ...

    async def observe(self, target: OnlineTarget) -> OnlineSelection: ...


_SLUG = r"[a-z0-9]+(?:-[a-z0-9]+)*"
_PRICE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,2})?")


def _piece_tiers(prices: dict[int, int]) -> tuple[QuantityTier, ...]:
    """Підтверджена ціна за одну продажну одиницю для всієї партії, межі включні."""
    levels = sorted(prices.items())
    one = Decimal(1)
    return tuple(QuantityTier(
        minimum=Decimal(start), maximum=Decimal(levels[index + 1][0] - 1) if index + 1 < len(levels) else None,
        step=one, unit="piece", pack_size=one, price=Decimal(price) / 100, mode="all",
    ) for index, (start, price) in enumerate(levels))


class _ListRows:
    """Одна сторінка, незалежні результати розділу та вибраних позицій."""

    def __init__(self, targets: tuple[OnlineTarget, ...]) -> None:
        self.targets = targets
        self._rows: dict[str | None, list[tuple | None]] = {
            None if target.kind == "category" else target.key: [] for target in targets
        }
        self._offers: dict[tuple, OnlineObservation | None] = {}

    def failure(self, status: SelectionStatus, unresolved: int = 0) -> tuple[OnlineSelection, ...]:
        return tuple(OnlineSelection(t, status, inspected=unresolved, unresolved=unresolved) for t in self.targets)

    def wants(self, keys: set[str]) -> bool:
        return None in self._rows or not keys.isdisjoint(self._rows)

    def add(self, keys: set[str] | None, item: OnlineObservation | None) -> None:
        identity = None
        if item is not None:
            identity = (item.seller_id, item.listing_id, item.variant_id)
            if self._offers.setdefault(identity, item) != item:
                # Конфлікт ідентичності спільний, навіть якщо URL відрізняються.
                self._offers[identity] = None
        if keys is None:
            # Не можна виключити збіг із жодною ціллю: пошкоджений ключ у списку.
            for rows in self._rows.values():
                rows.append(None)
            return
        if None in self._rows:
            self._rows[None].append(identity)
        for key in keys:
            if key in self._rows:
                self._rows[key].append(identity)

    def results(self) -> tuple[OnlineSelection, ...]:
        return tuple(self._select(target) for target in self.targets)

    def _select(self, target: OnlineTarget) -> OnlineSelection:
        rows = self._rows[None if target.kind == "category" else target.key]
        observations = {}
        unresolved = 0
        for identity in rows:
            if identity is None or (item := self._offers[identity]) is None:
                unresolved += 1
            else:
                observations[identity] = item
        result = tuple(observations.values())
        if unresolved:
            status = "partial"
        elif not result:
            status = "not_seen"
        elif any(item.availability == "unknown" for item in result):
            status = "unknown_availability"
        else:
            status = "observed"
        return OnlineSelection(target, status, result, len(rows), unresolved)


def _price_kop(offer: dict) -> int | None:
    if offer.get("@type") != "Offer" or offer.get("priceCurrency") != "UAH":
        return None
    price = str(offer.get("price"))
    return (int(Decimal(price) * 100) or None) if _PRICE.fullmatch(price) else None


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _id(value: object) -> str | None:
    if type(value) is int and value > 0:
        return str(value)
    return value if isinstance(value, str) and value.strip() else None


def _image(value: object, host: str) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
    except ValueError:
        return None
    return value if url.scheme == "https" and url.netloc == host and url.path.startswith("/") else None


class _Page(HTMLParser):
    def __init__(self, body: bytes, state_prefix: str | None = None) -> None:
        super().__init__()
        self.canonicals: set[str] = set()
        self.documents: list[dict] = []
        self.states: list[str] = []
        self._state_prefix = state_prefix
        self._script_type: str | None = None
        self.feed(body.decode("utf-8", errors="replace"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self._script_type = dict(attrs).get("type", "")
        elif tag == "link":
            attrs = dict(attrs)
            if attrs.get("rel") == "canonical" and (href := attrs.get("href")):
                self.canonicals.add(href)

    def handle_endtag(self, tag):
        if tag == "script":
            self._script_type = None

    def handle_data(self, data):
        if self._script_type == "application/ld+json":
            try:
                document = json.loads(data)
            except (ValueError, RecursionError):
                return
            if isinstance(document, dict):
                self.documents.append(document)
        elif self._script_type == "" and self._state_prefix and (data := data.lstrip()).startswith(self._state_prefix):
            self.states.append(data)


class OnlineHttp(Protocol):
    """Тільки однозначний публічний GET через спільний HttpClient."""

    async def request(self, method: str, url: str, *, browser_fallback: bool,
                      single_attempt: bool) -> HttpResponse: ...


async def _fetch(http: OnlineHttp, url: str) -> HttpResponse | None:
    # Одна спроба, без перенаправлень і виконання JS. HostPaused не перехоплюємо.
    try:
        return await http.request("GET", url, browser_fallback=False, single_attempt=True)
    except (aiohttp.ClientError, TimeoutError):
        return None
