"""Публічний каталог АТБ у сеансі самовивозу вибраного магазину."""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin, urlsplit

from aiohttp import ClientError, CookieJar

from ..catalog.atb_categories import ATB_SECTIONS
from ..clock import Clock
from ..geo import distance_km
from ..http import HostBlocked, HostPaused, HttpClient
from ..normalize import normalize
from .atb_catalog import CatalogNavigation, CategoryCursor
from .base import Coordinates, Offer, ProviderError, Stock, Store
from .catalog import CatalogPage, CatalogSkip

_ROOT = "https://www.atbmarket.com/"
_ONLINE_SHOP = "101332"
_SESSION_TTL = timedelta(hours=12)
_STOCK_TTL = timedelta(days=1)
_XHR = {"X-Requested-With": "XMLHttpRequest"}
_FORM = {**_XHR, "Referer": _ROOT, "Content-Type": "application/x-www-form-urlencoded"}
_LOG = logging.getLogger(__name__)


@dataclass(slots=True)
class _Card:
    product: dict = field(default_factory=dict)
    title: str = ""
    href: str = ""
    image: str = ""
    price: str = ""
    old_price: str = ""
    card_price: str = ""
    unit: str = ""


class _Page(HTMLParser):
    def __init__(self, html: str, nav: CatalogNavigation | None = None) -> None:
        super().__init__()
        self.nav = nav
        self.meta: dict[str, str] = {}
        self.options: dict[str, tuple[str, str]] = {}
        self.cards: list[_Card] = []
        self.store = ""
        self.shelf = False
        self.empty = False
        self._card: _Card | None = None
        self._title = False
        self._capture: tuple[str, str, str, str, list[str]] | None = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        classes = (attr.get("class") or "").split()
        if self.nav is not None:
            self.nav.start(tag, attr, classes)
        if tag == "meta" and attr.get("name") in ("csrf-param", "csrf-token"):
            self.meta[attr["name"]] = attr.get("content") or ""
        elif tag == "form" and "header-search" in classes:
            self.store = attr.get("data-search") or ""
        elif tag == "input" and attr.get("id") == "self-delivery":
            self.shelf = "checked" in attr
        elif tag == "option" and (key := attr.get("data-cityid") or attr.get("value")):
            self._capture = (tag, "option", key, attr.get("data-coord") or "", [])
        elif tag == "article" and "catalog-item" in classes:
            self._card = _Card()
            self._title = False
        elif tag == "div" and "info-page__text-title" in classes:
            self._capture = (tag, "empty", "", "", [])
        elif self._card is not None:
            if "data-productid" in attr:
                self._card.product = attr
            elif tag == "img" and "catalog-item__img" in classes:
                self._card.image = attr.get("src") or ""
            elif tag == "div" and "catalog-item__title" in classes:
                self._title = True
            elif tag == "a" and self._title:
                self._card.href = attr.get("href") or ""
                self._capture = (tag, "title", "", "", [])
                self._title = False
            elif tag == "data":
                value = attr.get("value") or ""
                if "product-price__top" in classes:
                    self._card.price = value
                elif "product-price__bottom" in classes:
                    self._card.old_price = value
                elif "atbcard-sale__price-top" in classes:
                    self._card.card_price = value
            elif "product-price__unit" in classes:
                self._capture = (tag, "unit", "", "", [])

    def handle_data(self, data):
        if self.nav is not None:
            self.nav.text(data)
        if self._capture is not None:
            self._capture[-1].append(data)

    def handle_endtag(self, tag):
        if self.nav is not None:
            self.nav.end(tag)
        if self._capture is not None and self._capture[0] == tag:
            _, kind, key, coord, parts = self._capture
            value = " ".join("".join(parts).split())
            self._capture = None
            if kind == "option":
                self.options[key] = value, coord
            elif kind == "empty":
                self.empty = value == "В обраній категорії немає товарів"
            elif self._card is not None:
                setattr(self._card, kind, value)
        if tag == "article" and self._card is not None:
            self.cards.append(self._card)
            self._card = None


def _city_catalog(page: _Page) -> dict[str, tuple[str, str, Coordinates]]:
    result = {}
    for key, (name, position) in page.options.items():
        if position:
            try:
                lat, lon, *_ = map(float, position.split(","))
            except ValueError:
                continue
            result[name.casefold()] = key, name, (lat, lon)
    if not result:
        raise ProviderError("format_changed")
    return result


def _money(value: str) -> Decimal | None:
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount > 0 else None


def _offer(card: _Card, store: Store, now: datetime) -> Offer:
    code = card.product.get("data-productid") or ""
    price = _money(card.price)
    if not code.isascii() or not code.isdecimal() or not card.title or not card.href.startswith("/product/") or price is None:
        raise ProviderError("format_changed")
    unit = card.unit.casefold().removeprefix("/").replace(" ", "")
    per_100g = unit in {"100г", "100гр"}
    weighted = per_100g or unit == "кг"
    item = normalize(card.title, price, old_price=_money(card.old_price), weighted=weighted,
                     price_weight_g=100 if per_100g else 1000)
    card_price = _money(card.card_price)
    image = urljoin(_ROOT, card.image) if card.image else None
    if image is not None and urlsplit(image).hostname != "src.zakaz.atbmarket.com":
        image = None
    return Offer("atb", store.store_id, "store", code, card.title, item.price, urljoin(_ROOT, card.href),
                 "unknown", now, old_price=item.old_price, brand=card.product.get("data-brand") or None,
                 size_value=item.size_value, size_unit=item.size_unit, unit_price=item.unit_price,
                 unit_price_unit=item.unit_price_unit, image=image,
                 category=card.product.get("data-category") or None,
                 weighted=weighted, card_price=card_price * 10 if card_price is not None and per_100g else card_price,
                 sale_kind=item.sale_kind, pack_count=item.pack_count,
                 conditional_offer=f"З карткою АТБ — {card_price:.2f} ₴" if card_price is not None else None)


class AtbProvider:
    def __init__(self, http: HttpClient, clock: Clock) -> None:
        self._http = http
        self._clock = clock
        self._cities: dict[str, tuple[str, str, Coordinates]] = {}
        self._sessions: dict[str, tuple[datetime, CookieJar]] = {}
        self._stock: dict[tuple[str, str], tuple[datetime, frozenset[str]]] = {}
        # Браузерний транспорт має спільний профіль: не перемикаємо магазин посеред запиту.
        self._catalog_lock = asyncio.Lock()
        self._stock_lock = asyncio.Lock()

    async def _request(self, method, path, *, missing=False, **kwargs):
        try:
            response = await self._http.request(method, _ROOT + path, **kwargs)
        except HostPaused as exc:
            raise ProviderError("paused", until=exc.until) from exc
        except HostBlocked as exc:
            raise ProviderError("blocked", until=exc.until) from exc
        except (ClientError, OSError) as exc:
            raise ProviderError("unavailable") from exc
        if missing and response.status == 404:
            return None
        if response.status < 200 or response.status >= 300:
            raise ProviderError("unavailable")
        return response

    @staticmethod
    def _json(response):
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderError("format_changed") from exc

    async def _page(self, path, *, nav: CatalogNavigation | None = None, **kwargs):
        response = await self._request("GET", path, **kwargs)
        return _Page(response.body.decode("utf-8", errors="replace"), nav)

    async def _home(self, jar):
        home = await self._page("", cookies=jar)
        self._cities = _city_catalog(home)
        return home

    async def _post(self, path, fields, home, jar):
        param, token = home.meta.get("csrf-param"), home.meta.get("csrf-token")
        if not param or not token:
            raise ProviderError("format_changed")
        response = await self._request("POST", path, headers=_FORM,
                                       data=urlencode({**fields, param: token}), cookies=jar)
        return self._json(response)

    async def stores(self, home: Coordinates, city: str) -> list[Store]:
        async with self._catalog_lock:
            jar = CookieJar()
            page = await self._home(jar)
            city_id, name, _ = self._select_city(home, city)
            data = await self._post("site/getstore", {"city": city_id}, page, jar)
        if not isinstance(data, dict) or not isinstance(data.get("optselect"), str) or not isinstance(data.get("coordinates"), list):
            raise ProviderError("format_changed")
        options = _Page(data["optselect"]).options
        try:
            return [Store("atb", (key := str(row["id"])), "АТБ", options[key][0],
                          float(row["lat"]), float(row["lng"]), name) for row in data["coordinates"]]
        except (TypeError, KeyError, ValueError) as exc:
            raise ProviderError("format_changed") from exc

    def _select_city(self, position: Coordinates, city: str | None):
        city = (city or "").strip().casefold()
        if city in self._cities:
            return self._cities[city]
        return min(self._cities.values(), key=lambda row: distance_km(position, row[2]))

    async def _pickup(self, store: Store):
        jar = CookieJar()
        home = await self._home(jar)
        city_id, _, _ = self._select_city((store.lat, store.lon), store.city)
        result = await self._post("site/setdelivery", {"delivery": 0, "user_store": store.store_id,
                                                       "cityid": city_id}, home, jar)
        if not isinstance(result, dict) or result.get("res") != "ok":
            raise ProviderError("format_changed")
        self._sessions[store.store_id] = self._clock.now() + _SESSION_TTL, jar
        return jar

    def _active_session(self, store: Store) -> CookieJar | None:
        cached = self._sessions.get(store.store_id)
        return cached[1] if cached and cached[0] > self._clock.now() else None

    def catalog_overhead(self, store: Store, *, first: bool) -> int:
        # Перша сторінка потребує меню, а вибір самовивозу — лише новий сеанс.
        return int(first) + (2 if self._active_session(store) is None else 0)

    async def _session(self, store: Store) -> CookieJar:
        active = self._active_session(store)
        return active if active is not None else await self._pickup(store)

    async def _pickup_page(self, store: Store, jar: CookieJar, path: str, nav: CatalogNavigation) -> _Page:
        page = await self._page(path, cookies=jar, nav=nav)
        if page.store != store.store_id or not page.shelf:
            self._sessions.pop(store.store_id, None)
            raise ProviderError("format_changed")
        return page

    async def catalog_page(self, store: Store, cursor: str | None, limit: int, *,
                           selected_roots: frozenset[str] = frozenset()) -> CatalogPage:
        """Сторінка явно дозволеної гілки. Сирі категорії та лічильники лишаються для D13."""
        if (store.chain != "atb" or store.pickup_mode != "shelf" or not store.store_id.isascii()
                or not store.store_id.isdecimal() or limit < 1
                or not selected_roots or not selected_roots <= ATB_SECTIONS.keys()
                or any(ATB_SECTIONS[root].parent in selected_roots for root in selected_roots)):
            raise ProviderError("format_changed")
        state = CategoryCursor.decode(cursor, store.store_id, selected_roots) if cursor is not None else None
        async with self._catalog_lock:
            jar = await self._session(store)
            if state is None:
                menu = CatalogNavigation()
                await self._pickup_page(store, jar, "", menu)
                state = menu.first(selected_roots)
            nav = CatalogNavigation()
            page = await self._pickup_page(store, jar, state.path, nav)
            shops = {card.product.get("data-shopid") or "" for card in page.cards}
            if (len(shops) != 1 or not (shop := shops.pop()).isascii() or not shop.isdecimal()
                    or shop == _ONLINE_SHOP or (state.shop and state.shop != shop)):
                self._sessions.pop(store.store_id, None)
                raise ProviderError("format_changed")

        if len(page.cards) > limit:
            raise ProviderError("format_changed")
        total, following = nav.advance(state, store.store_id, shop, len(page.cards), selected_roots)
        offers, skipped, seen = [], [], set()
        now = self._clock.now()
        section = ATB_SECTIONS[state.root]
        for card in page.cards:
            if section.parent and card.product.get("data-category") not in section.categories:
                raise ProviderError("format_changed")
            code = card.product.get("data-productid") or ""
            if not code.isascii() or not code.isdecimal() or code in seen:
                raise ProviderError("format_changed")
            seen.add(code)
            try:
                offers.append(_offer(card, store, now))
            except ProviderError:
                reason = "no_price" if not card.price else "invalid_price" if _money(card.price) is None else "invalid_row"
                skipped.append(CatalogSkip(code, card.product.get("data-category") or None, reason))
        return CatalogPage("atb", store.store_id, tuple(offers), tuple(skipped), None,
                           following.encode(store.store_id, selected_roots) if following else None,
                           state.root, total, following is None or following.root != state.root)

    async def search(self, store: Store, query: str, limit: int) -> list[Offer]:
        async with self._catalog_lock:
            jar = await self._session(store)
            for attempt in range(2):
                page = await self._page("sch", params={"query": query}, cookies=jar)
                shops = {card.product.get("data-shopid") for card in page.cards}
                local_cards = len(shops) == 1 and not shops & {None, "", _ONLINE_SHOP}
                if page.store == store.store_id and page.shelf and (not shops or local_cards):
                    if page.cards:
                        return [_offer(card, store, self._clock.now()) for card in page.cards[:limit]]
                    if page.empty:
                        return []
                    raise ProviderError("format_changed")
                self._sessions.pop(store.store_id, None)
                if attempt == 0:
                    jar = await self._pickup(store)
            _LOG.warning("АТБ не підтвердив сеанс магазину %s", store.store_id)
            raise ProviderError("format_changed")

    async def fetch_offer(self, store: Store, product_ref: str) -> Offer | None:
        return next((offer for offer in await self.search(store, product_ref, 20)
                     if offer.product_id == product_ref), None)

    def availability_until(self, store: Store, product_ref: str) -> datetime | None:
        if not self._cities:
            return None
        city_id, _, _ = self._select_city((store.lat, store.lon), store.city)
        cached = self._stock.get((city_id, product_ref))
        return cached[0] if cached else None

    async def availability(self, store: Store, offers: Sequence[Offer]) -> dict[str, Stock]:
        if not offers:
            return {}
        if not self._cities:
            async with self._catalog_lock:
                if not self._cities:
                    await self._home(CookieJar())
        city_id, _, _ = self._select_city((store.lat, store.lon), store.city)
        result = {}
        async with self._stock_lock:
            for offer in offers:
                key = city_id, offer.product_id
                cached = self._stock.get(key)
                if cached is None or cached[0] <= self._clock.now():
                    response = await self._request("GET", "shop/shop-store/list-by-city", missing=True, headers=_XHR,
                                                   params={"product_code": offer.product_id, "city_id": city_id})
                    data = [] if response is None else self._json(response)
                    if not isinstance(data, list) or any(not isinstance(row, dict) or "id" not in row for row in data):
                        raise ProviderError("format_changed")
                    cached = self._clock.now() + _STOCK_TTL, frozenset(str(row["id"]) for row in data)
                    self._stock[key] = cached
                result[offer.product_key] = "in_stock" if store.store_id in cached[1] else "out_of_stock"
        return result
