"""Відкриті картки та денні графіки Мінфіну, незалежно від розкладу й БД."""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from html.parser import HTMLParser
import re
from typing import ClassVar
from urllib.parse import urljoin
from xml.etree import ElementTree

from aiohttp import ClientError
from yarl import URL

from ..clock import Clock
from ..http import HostBlocked, HostPaused, HttpClient
from ..package_history import checked_gtin
from ..providers.base import ProviderError

_HOST = "https://index.minfin.com.ua"
_INDEX_PATH = "/ua/markets/wares/prods/"
_GRAPH_PATH = "/markets/wares/prods/svg.new.php"
ROOT = _HOST + _INDEX_PATH
# Єдине покриття, підтверджене записаною вибіркою. Решта шляхів не є доказом
# категорії і під обмеженою політикою не дають права на запит картки.
_CATEGORY_COVERAGE = {"dairy": ("dairy",)}
_PRODUCT_CATEGORIES = {("dairy", "milk"): "milk"}


def category_coverage(category_url: str) -> tuple[str, ...]:
    return _CATEGORY_COVERAGE.get(URL(category_url).path.removeprefix(_INDEX_PATH).strip("/"), ())


def product_category(page_url: str) -> str | None:
    group = URL(page_url).path.removeprefix(_INDEX_PATH).strip("/")
    return _PRODUCT_CATEGORIES.get(tuple(group.split("/")))
_CHAINS = frozenset({"auchan", "megamarket", "metro", "novus"})
_CATEGORY = re.compile(f"{_INDEX_PATH}[a-z0-9-]+/")
_PRODUCT = re.compile(f"{_INDEX_PATH}[a-z0-9-]+/[a-z0-9-]+/")
_EAN = re.compile(r"--([0-9]{8,14})/?$")
_SVG = "{http://www.w3.org/2000/svg}"
_TOOLTIP = re.compile(r"sh\(-?[0-9]+,-?[0-9]+,-?[0-9]+,'([^']+)'\);?")
_DAY = re.compile(r"([0-9]{2})\.([0-9]{2})\.([0-9]{4})")
_PRICE = re.compile(r"[0-9]+,[0-9]{2}")


@dataclass(frozen=True, slots=True)
class MinfinProduct:
    source_url: str
    svg_url: URL
    # GTIN за посиланням мережі на отриманій картці, не за днем історичної ціни.
    gtins: dict[str, str]


@dataclass(frozen=True, slots=True)
class MinfinPrice:
    """Денний факт мережі й картки, ще не прив'язаний до історичного GTIN."""

    chain: str
    day: date
    price: Decimal
    source_url: str
    fetched_at: datetime
    source: ClassVar[str] = "minfin"
    source_scope: ClassVar[str] = "unknown"
    price_kind: ClassVar[str] = "unknown"
    old_price: ClassVar[None] = None
    promo: ClassVar[str] = "unknown"
    promo_until: ClassVar[None] = None
    region: ClassVar[None] = None
    source_updated_at: ClassVar[None] = None


def _minfin(url: URL) -> bool:
    return url.scheme == "https" and url.raw_authority == "index.minfin.com.ua" and not url.raw_fragment


def _direct_product(url: URL) -> bool:
    return bool(_minfin(url) and _PRODUCT.fullmatch(url.raw_path) and url.raw_query_string.startswith("k=")
                and len(url.raw_query_string) > 2 and "&" not in url.raw_query_string)


def _category(url: URL) -> bool:
    return bool(_minfin(url) and _CATEGORY.fullmatch(url.raw_path) and not url.raw_query_string)


def _claim(href: str) -> tuple[str, str] | None:
    url = URL(href)
    host = url.raw_authority
    chain, suffix, end = host.partition(".zakaz.ua")
    match = (_EAN.search(url.raw_path)
             if suffix and not end and chain in _CHAINS and url.scheme == "https" and "/products/" in url.raw_path
             else None)
    if match is not None:
        raw = match[1]
        if len(raw) in (12, 13, 14) and (code := checked_gtin(raw.zfill(13))) and code != "0000000000000":
            return chain, code
    return None


class _Page(HTMLParser):
    def __init__(self, body: bytes) -> None:
        super().__init__()
        self.anchors: list[str] = []
        self.graphs: list[str] = []
        self.claims: dict[str, set[str]] = {}
        self._shop_cell = False
        try:
            self.feed(body.decode("utf-8"))
            self.close()
        except (UnicodeError, ValueError) as exc:
            raise ProviderError("format_changed") from exc

    def handle_starttag(self, tag, attrs):
        if tag not in {"td", "tr", "table", "a", "object"}:
            return
        attrs = dict(attrs)
        if tag == "td":
            self._shop_cell = "wp-inner" in (attrs.get("class") or "").split()
        elif tag in {"tr", "table"}:
            self._shop_cell = False
        elif tag == "a" and (href := attrs.get("href")):
            self.anchors.append(href)
            if self._shop_cell and (claim := _claim(href)):
                chain, code = claim
                self.claims.setdefault(chain, set()).add(code)
        elif tag == "object" and attrs.get("type") == "image/svg+xml" and (graph := attrs.get("data")):
            self.graphs.append(graph)

    def handle_endtag(self, tag):
        if tag in {"td", "tr", "table"}:
            self._shop_cell = False


def _links(body: bytes, source_url: str, accept: Callable[[URL], bool]) -> list[str]:
    links = {}
    for href in _Page(body).anchors:
        try:
            url = URL(urljoin(source_url, href))
        except ValueError:
            continue
        if accept(url):
            links[str(url)] = None
    if not links:
        raise ProviderError("format_changed")
    return list(links)


def _product(body: bytes, page: str) -> MinfinProduct:
    parsed = _Page(body)
    graphs = set()
    for graph in parsed.graphs:
        try:
            url = URL(urljoin(page, graph), encoded=True)
        except ValueError:
            continue
        if not _minfin(url) or url.raw_path != _GRAPH_PATH:
            continue
        fields = set(url.raw_query_string.split("&"))
        if ({"daily=1", "shop=1"} <= fields and any(field.startswith("k=") and len(field) > 2 for field in fields)
                and not any(field.startswith("month=") for field in fields)):
            graphs.add(url)
    if len(graphs) != 1:
        raise ProviderError("format_changed")
    return MinfinProduct(page, graphs.pop(), {chain: next(iter(codes)) for chain, codes in parsed.claims.items()
                                              if len(codes) == 1})


def _columns(graph: ElementTree.Element) -> list[str | None]:
    hints = graph.findall(f".//{_SVG}g[@id='hintbox']")
    if len(hints) != 1:
        raise ValueError("hintbox")
    labels = {}
    fields = {}
    has_day = False
    for item in hints[0].iterfind(f"{_SVG}text"):
        pos = item.attrib["y"]
        if (name := item.get("id")) is None:
            label = (item.text or "").strip().lower()
            if pos in labels or not label:
                raise ValueError("hint label")
            labels[pos] = label if label in _CHAINS else None
        elif name == "hint0" and not has_day:
            has_day = True
        else:
            match = re.fullmatch(r"hint([1-9][0-9]*)", name)
            if match is None or int(match[1]) in fields:
                raise ValueError("hint field")
            fields[int(match[1])] = pos
    if not has_day or not fields or len(fields) != len(labels) or set(fields.values()) != labels.keys():
        raise ValueError("hint columns")
    columns = [labels[fields[i]] for i in range(1, len(fields) + 1)]
    known = [chain for chain in columns if chain is not None]
    if len(known) != len(set(known)):
        raise ValueError("duplicate chain")
    return columns


def _prices(body: bytes, source_url: str, fetched_at: datetime, month: date | None) -> list[MinfinPrice]:
    try:
        # Стандартний зовнішній DOCTYPE SVG не завантажується ElementTree.
        # У джерела немає внутрішніх оголошень сутностей.
        svg = body.decode("utf-8-sig")
        if "<!ENTITY" in svg:
            raise ValueError("SVG entity declaration")
        graph = ElementTree.fromstring(svg)
        if graph.tag != f"{_SVG}svg":
            raise ValueError("SVG root")
        columns = _columns(graph)
        points = []
        days = set()
        for rect in graph.iterfind(f".//{_SVG}rect[@onmouseover]"):
            row = _TOOLTIP.fullmatch(rect.attrib["onmouseover"])
            if row is None:
                raise ValueError("tooltip")
            raw_day, *values = row[1].split(" ")
            parsed_day = _DAY.fullmatch(raw_day)
            if parsed_day is None or len(values) != len(columns):
                raise ValueError("tooltip fields")
            day = date(int(parsed_day[3]), int(parsed_day[2]), int(parsed_day[1]))
            if day in days or month is not None and (day.year, day.month) != (month.year, month.month):
                raise ValueError("tooltip date outside the requested series")
            days.add(day)
            for chain, value in zip(columns, values):
                if chain is not None and value:
                    if not _PRICE.fullmatch(value) or (price := Decimal(value.replace(",", "."))) <= 0:
                        raise ValueError("tooltip price")
                    points.append(MinfinPrice(chain, day, price, source_url, fetched_at))
        if not days:
            raise ValueError("no daily data markers")
        return points
    except (ElementTree.ParseError, ValueError, KeyError) as exc:
        raise ProviderError("format_changed") from exc


class MinfinSource:
    def __init__(self, http: HttpClient, clock: Clock, *,
                 before_send: Callable[[], Awaitable[None]] | None = None,
                 browser_fallback: bool = False) -> None:
        self._http = http
        self._clock = clock
        self._before_send = before_send
        self._browser_fallback = browser_fallback

    async def _get(self, url: str | URL) -> bytes:
        try:
            response = await self._http.request("GET", url, single_attempt=True, before_send=self._before_send,
                                                browser_fallback=self._browser_fallback)
        except HostPaused as exc:
            raise ProviderError("paused", until=exc.until) from exc
        except HostBlocked as exc:
            raise ProviderError("blocked", until=exc.until) from exc
        except (ClientError, OSError) as exc:
            raise ProviderError("unavailable") from exc
        if not 200 <= response.status < 300:
            raise ProviderError("unavailable")
        return response.body

    async def categories(self) -> list[str]:
        return _links(await self._get(ROOT), ROOT, _category)

    async def products(self, category_url: str) -> list[str]:
        url = URL(category_url)
        if not _category(url):
            raise ValueError("Invalid Minfin category URL")
        return _links(await self._get(url), str(url),
                      lambda link: _direct_product(link) and link.raw_path.startswith(url.raw_path))

    async def product(self, page_url: str) -> MinfinProduct:
        url = URL(page_url)
        if not _direct_product(url):
            raise ValueError("Invalid Minfin product URL")
        return _product(await self._get(url), str(url))

    async def daily(self, product: MinfinProduct, *, month: date | None = None) -> list[MinfinPrice]:
        url = product.svg_url
        if not _minfin(url) or url.raw_path != _GRAPH_PATH:
            raise ValueError("Invalid Minfin SVG URL")
        if month is not None:
            path, _, query = str(url).partition("?")
            url = URL(f"{path}?month={month:%Y-%m}&{query}", encoded=True)
        body = await self._get(url)
        return _prices(body, product.source_url, self._clock.now(), month)
