"""Публічні ціни Аврори й залишки окремих магазинів."""

import asyncio
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from html.parser import HTMLParser
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from aiohttp import ClientError

from ..clock import Clock
from ..http import HostBlocked, HostPaused, HttpClient, HttpResponse
from ..normalize import normalize
from ..quantity_offers import PublicQuantityOffer
from .base import Coordinates, Offer, ProviderError, Stock, Store
from .zakaz import _coordinate, _parse_rows, _text

LOGGER = logging.getLogger(__name__)
ROOT = "https://avrora.ua/index.php"
AJAX = {"X-Requested-With": "XMLHttpRequest"}
TTL = timedelta(hours=24)
PAGE_SIZE = 250
STOCKS: dict[str, Stock] = {"in_shop_many": "in_stock", "in_shop": "running_out", "out_of_shop": "out_of_stock"}
_CONDITION = re.compile(r"від\s+\d+\s*шт|при\s+купівлі|\d+\s*\+\s*\d+", re.IGNORECASE)
_VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())


class ProductCodes(Protocol):
    async def avrora_product_code(self, product_id: str) -> str | None: ...

    async def save_avrora_product_code(self, product_id: str, code: str) -> None: ...


def _identifier(value: object) -> str:
    result = str(value)
    if not result.isascii() or not result.isdigit():
        raise ValueError
    return result


@dataclass(slots=True)
class _Card:
    product_id: str
    title: str = ""
    url: str = ""
    image: str | None = None
    price: str = ""
    old_price: str = ""
    code: str = ""
    condition: str = ""


class _Page(HTMLParser):
    def __init__(self, html: str, *, detail: bool = False) -> None:
        super().__init__()
        self.cards: list[_Card] = []
        self.stock: dict[str, Stock] = {}
        self.empty_search = self.stock_popup = self.empty_stock = False
        self._detail = detail
        self._canonical = ""
        self._image: str | None = None
        self._card: _Card | None = None
        self._divs = 0
        self._card_depth = 0
        self._link = ""
        self._field: str | None = None
        self._tag = ""
        self._depth = 0
        self._parts: list[str] = []
        self._ld = False
        self.product_code = ""
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        classes = (attrs.get("class") or "").split()
        if tag == "div":
            self._divs += 1
            self.empty_search |= "not-found-search" in classes
            self.stock_popup |= attrs.get("id") == "tygh_in_another_shop"
            self.empty_stock |= "checkout-stock-unavailable" in classes
            card_class = "ty-product-detail" if self._detail else "ty-grid-list__item"
            if card_class in classes and (product_id := attrs.get("data-product-id")):
                self._card = _Card(product_id, url=self._canonical, image=self._image)
                self._card_depth = self._divs
                self._link = ""
                self.cards.append(self._card)
        if tag == "link" and attrs.get("rel") == "canonical":
            self._canonical = attrs.get("href") or ""
        if tag == "meta" and attrs.get("property") == "og:image":
            self._image = attrs.get("content")
        if tag == "script" and self._detail and attrs.get("type") == "application/ld+json":
            self._ld = True
        if tag == "input" and self.stock_popup and "shop-data" in classes:
            store_id, status = attrs.get("data-shop-number"), attrs.get("data-shop-status")
            if not store_id or status not in STOCKS:
                raise ProviderError("format_changed")
            self.stock[store_id] = STOCKS[status]
        card = self._card
        if card is None:
            return
        if self._field is not None:
            if tag == self._tag:
                self._depth += 1
            return
        if tag == "a":
            self._link = attrs.get("href") or ""
            if "product-title" in classes:
                card.url = self._link or card.url
                card.title = attrs.get("title") or card.title
                if not card.title:
                    self._capture(tag, "title")
        elif tag == "img" and "gallery-products__general" in classes:
            card.image = attrs.get("src")
            card.title = attrs.get("alt") or card.title
            card.url = self._link or card.url
        elif "ty-product-block-title" in classes and not card.title:
            self._capture(tag, "title")
        elif "product-label--wrap" in classes:
            self._capture(tag, "condition")
        elif tag == "span":
            element_id = attrs.get("id") or ""
            for prefix, field in (("sec_discounted_price_", "price"), ("sec_list_price_", "old_price"),
                                  ("product_code_", "code")):
                if element_id == prefix + card.product_id:
                    self._capture(tag, field)
                    break

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def _capture(self, tag: str, field: str) -> None:
        self._tag, self._field, self._depth = tag, field, 1

    def handle_data(self, data):
        if self._ld and re.search(r'"@type"\s*:\s*"Product"', data):
            if match := re.search(r'"sku"\s*:\s*"([0-9]+)"', data):
                self.product_code = match[1]
        elif self._field is not None:
            self._parts.append(data)

    def handle_endtag(self, tag):
        if tag == "script":
            self._ld = False
        if self._field is not None and tag == self._tag:
            self._depth -= 1
            if not self._depth:
                text = " ".join(" ".join(self._parts).split())
                if text and (self._field != "condition" or _CONDITION.search(text)):
                    setattr(self._card, self._field, text)
                self._parts.clear()
                self._field = None
        if tag == "a":
            self._link = ""
        if tag == "div":
            if self._card_depth == self._divs and self._card is not None:
                self._card = None
            self._divs -= 1


def _money(value: str) -> Decimal:
    return Decimal(_identifier("".join(value.split())))


def _offer(store: Store, card: _Card, seen_at: datetime) -> Offer:
    title = _text(card.title)
    item = normalize(title, _money(card.price), old_price=_money(card.old_price) if card.old_price else None)
    return Offer("avrora", store.store_id, "chain", _identifier(card.product_id), title, item.price,
                 urljoin(ROOT, _text(card.url)), "unknown", seen_at, old_price=item.old_price,
                 image=urljoin(ROOT, card.image) if card.image else None, size_value=item.size_value,
                 size_unit=item.size_unit, unit_price=item.unit_price, unit_price_unit=item.unit_price_unit,
                 conditional_offer=card.condition or None, sale_kind=item.sale_kind, pack_count=item.pack_count,
                 public_quantity=PublicQuantityOffer(card.condition) if card.condition else None)


class AvroraProvider:
    def __init__(self, http: HttpClient, clock: Clock, codes: ProductCodes | None = None) -> None:
        self._http = http
        self._clock = clock
        self._codes = codes
        self._availability_lock = asyncio.Lock()
        self._cities: dict[str, str] = {}
        self._stock: dict[tuple[str, str], tuple[datetime, dict[str, Stock] | None]] = {}
        self._last_pruned: datetime | None = None
        self._learned_codes: dict[str, str] = {}

    async def _get(self, dispatch: str, *, ajax=False, **params):
        try:
            response = await self._http.request("GET", ROOT, params={"dispatch": dispatch, **params},
                                                headers=AJAX if ajax else None)
            if dispatch == "products.view" and response.status in (301, 302, 303, 307, 308):
                location = response.headers.get("Location") or response.headers.get("location")
                if not location:
                    raise ProviderError("format_changed")
                url = urljoin(ROOT, location)
                target = urlsplit(url)
                if (target.scheme, target.netloc) != ("https", "avrora.ua") or target.path == "/index.php":
                    raise ProviderError("format_changed")
                response = await self._http.request("GET", url)
        except HostPaused as exc:
            raise ProviderError("paused", until=exc.until) from exc
        except HostBlocked as exc:
            raise ProviderError("blocked", until=exc.until) from exc
        except (ClientError, OSError) as exc:
            raise ProviderError("unavailable") from exc
        if response.status == 404 and dispatch == "products.view":
            return None
        if response.status != 200:
            raise ProviderError("unavailable")
        return response

    @staticmethod
    def _objects(response: HttpResponse) -> tuple[list, int | None]:
        try:
            data = response.json()
            rows = data["objects"]
            if not isinstance(rows, list):
                raise ValueError
            total = data.get("total_objects")
            return rows, int(_identifier(total)) if total is not None else None
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderError("format_changed") from exc

    async def _city_id(self, city: str, *, refresh=False) -> str | None:
        if not refresh and city in self._cities:
            return self._cities[city]
        rows, _ = self._objects(await self._get("rescarriers.get_city_list", q=city, is_ajax=1))
        city_name = city.casefold()
        matches = []
        for row in rows:
            try:
                label = _text(row["text"]).split(",", 1)[0].casefold()
                kind, _, name = label.partition(" ")
                if label == city_name or (kind in ("місто", "село", "селище", "смт") and name == city_name):
                    matches.append((kind != "місто", _identifier(row["id"])))
            except (KeyError, TypeError, ValueError) as exc:
                raise ProviderError("format_changed") from exc
        if matches:
            matches.sort()
            self._cities[city] = matches[0][1]
            return matches[0][1]
        self._cities.pop(city, None)
        return None

    async def stores(self, home: Coordinates, city: str) -> list[Store]:
        if not (city_id := await self._city_id(city, refresh=True)):
            return []

        def parse(row):
            return Store("avrora", _identifier(row["shopNumber"]), "Аврора", _text(row["full_title"]),
                         _coordinate(row["latitude"], 90), _coordinate(row["longitude"], 180), city)

        stores = {}
        seen, page = 0, 1
        while True:
            params = {"page": page} if page > 1 else {}
            rows, total = self._objects(await self._get("rescarriers.get_stores", city_id=city_id,
                                                        is_ajax=1, page_size=PAGE_SIZE, **params))
            before = len(stores)
            stores.update((store.store_id, store) for store in _parse_rows(rows, parse))
            seen += len(rows)
            if total is None or seen >= total:
                return list(stores.values())
            if len(stores) == before:
                raise ProviderError("format_changed")
            page += 1

    async def search(self, store: Store, query: str, limit: int) -> list[Offer]:
        if limit <= 0:
            return []
        response = await self._get("products.search", subcats="Y", status="A", pshort="Y", pfull="Y", pname="Y",
                                   pkeywords="Y", pcode_from_q="Y", search_performed="Y", items_per_page=48, q=query)
        page = self._page(response)
        if page.empty_search and not page.cards:
            return []
        offers = []
        seen_at = self._clock.now()
        for card in page.cards:
            try:
                offers.append(_offer(store, card, seen_at))
            except ValueError:
                LOGGER.warning("Пропущено картку Аврори з невідомим форматом: %s", card.product_id)
            if len(offers) == limit:
                break
        if not offers:
            raise ProviderError("format_changed")
        return offers

    @staticmethod
    def _page(response: HttpResponse, *, detail=False) -> _Page:
        try:
            return _Page(response.body.decode("utf-8"), detail=detail)
        except ValueError as exc:
            raise ProviderError("format_changed") from exc

    async def _detail(self, product_id: str) -> _Card | None:
        response = await self._get("products.view", product_id=product_id)
        if response is None:
            return None
        page = self._page(response, detail=True)
        card = next((card for card in page.cards if card.product_id == product_id), None)
        if card is None:
            raise ProviderError("format_changed")
        card.code = card.code or page.product_code
        return card

    async def fetch_offer(self, store: Store, product_ref: str) -> Offer | None:
        try:
            product_id = _identifier(product_ref)
        except ValueError:
            return None
        card = await self._detail(product_id)
        if card is None:
            return None
        try:
            return _offer(store, card, self._clock.now())
        except ValueError as exc:
            raise ProviderError("format_changed") from exc

    async def _product_code(self, product_id: str) -> str | None:
        if code := self._learned_codes.get(product_id):
            return code
        if self._codes is not None and (code := await self._codes.avrora_product_code(product_id)):
            return code
        card = await self._detail(product_id)
        if card is None:
            return None
        try:
            code = _identifier(card.code)
        except ValueError as exc:
            raise ProviderError("format_changed") from exc
        if self._codes is not None:
            await self._codes.save_avrora_product_code(product_id, code)
        else:
            self._learned_codes[product_id] = code
        return code

    def availability_until(self, store: Store, product_ref: str) -> datetime | None:
        city_id = self._cities.get(store.city) if store.city else None
        cached = self._stock.get((product_ref, city_id)) if city_id is not None else None
        return cached[0] if cached else None

    async def availability(self, store: Store, offers: Sequence[Offer]) -> dict[str, Stock]:
        if not offers:
            return {}
        async with self._availability_lock:
            return await self._availability(store, offers)

    async def _availability(self, store: Store, offers: Sequence[Offer]) -> dict[str, Stock]:
        city_id = await self._city_id(store.city) if store.city else None
        if not city_id:
            return dict.fromkeys((offer.product_key for offer in offers), "unknown")
        now = self._clock.now()
        if self._last_pruned is None or now >= self._last_pruned + TTL:
            self._stock = {key: row for key, row in self._stock.items() if row[0] > now}
            self._last_pruned = now
        result = {}
        for offer in offers:
            if offer.product_key in result:
                continue
            key = (offer.product_id, city_id)
            cached = self._stock.get(key)
            if cached is None or cached[0] <= now:
                if code := await self._product_code(offer.product_id):
                    response = await self._get("products.popup_get_item_in_shops", ajax=True,
                                               product_code=code, city_id=city_id)
                    page = self._page(response)
                    if not page.stock_popup or not (page.stock or page.empty_stock):
                        raise ProviderError("format_changed")
                    stocks = page.stock
                else:
                    stocks = None
                cached = (self._clock.now() + TTL, stocks)
                self._stock[key] = cached
            result[offer.product_key] = "unknown" if cached[1] is None else cached[1].get(store.store_id, "out_of_stock")
        return result
